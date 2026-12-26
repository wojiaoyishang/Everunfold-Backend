#!/usr/bin/env bash
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
show_setup_help() {
  cat <<'HELP'
Everunfold 独立后端

  ./setup.sh --docker install    在浏览器中创建或接管站点，使用 Docker
  ./setup.sh --native install    同一安装向导，直接在主机运行
  ./setup.sh                     选择部署方式并打开终端配置界面

首次安装时，请选择 PostgreSQL 和 Redis 所在的 Docker 网络，例如
  EVERUNFOLD_INSTALL_NETWORK=everunfold-network ./setup.sh --docker install
网络名会保存在配置中。默认 bridge 不提供容器名解析。
安装页默认使用 http://127.0.0.1:3080/setup，可用 EVERUNFOLD_INSTALL_PORT 修改端口。

其他操作可在 --docker 或 --native 后指定
  configure、build、deploy、init-deploy、start、check、init-db、migrate、export-node、sync、render
HELP
}
case "${1:-}" in
  -h|--help|help) show_setup_help; exit 0 ;;
  --docker|--native)
    case "${2:-}" in -h|--help|help) show_setup_help; exit 0 ;; esac
    ;;
esac
case "${1:-}" in
  --docker) shift; exec "$project_root/deploy/launcher.sh" "$@" ;;
  --native) exec "$project_root/deploy/launcher.sh" "$@" ;;
  "")
    [[ -t 0 && -t 1 ]] || { echo "用法：./setup.sh --docker 或 ./setup.sh --native" >&2; exit 2; }
    printf '\n\033[1;36mEverunfold · 部署方式\033[0m\n1. Docker\n2. 不使用 Docker\n'
    read -r -p "请选择 [1]: " choice
    case "${choice:-1}" in
      1) exec "$project_root/deploy/launcher.sh" ;;
      2) exec "$project_root/deploy/launcher.sh" --native ;;
      *) echo "请选择 1 或 2。" >&2; exit 2 ;;
    esac
    ;;
  *) show_setup_help >&2; exit 2 ;;
esac
