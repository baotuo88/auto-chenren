#!/usr/bin/env bash
# 一键运行：./run.sh internal --test-login
#          ./run.sh public --test-login
#          ./run.sh auto --code WH-A029-CN234
set -euo pipefail
cd "$(dirname "$0")"

MODE="${1:-auto}"
shift || true

if [[ ! -f config.yaml ]]; then
  cp config.example.yaml config.yaml
  echo "已生成 config.yaml，请按需修改 approve_page_url"
fi

if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "已生成 .env，请填写 MIS_USERNAME / MIS_PASSWORD 后重试"
  exit 1
fi

# shellcheck disable=SC1091
set -a
source .env
set +a

if [[ -z "${MIS_USERNAME:-}" || -z "${MIS_PASSWORD:-}" ]]; then
  echo "请在 .env 填写 MIS_USERNAME 与 MIS_PASSWORD"
  exit 1
fi

exec python3 src/main.py --mode "$MODE" "$@"
