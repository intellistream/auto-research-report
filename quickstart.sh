#!/usr/bin/env bash
# 安装并自检 auto-research-report 的 conda 环境。
#
# 用法：
#   bash quickstart.sh
#   ENV_NAME=sage-311 PYTHON_VERSION=3.12 bash quickstart.sh
#
# 行为：环境已存在则报错退出（不做删除或复用），安装 editable + dev 依赖后
# 依次执行 ruff check / ruff format --check / pytest / 离线 demo。

set -euo pipefail

ENV_NAME="${ENV_NAME:-auto-research-report}"
PYTHON_VERSION="${PYTHON_VERSION:-3.11}"
DEMO_DATE="${DEMO_DATE:-2026-10-24}"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

info() { printf '\n==> %s\n' "$*"; }
fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

run_in_env() {
  conda run --no-capture-output -n "$ENV_NAME" "$@"
}

command -v conda >/dev/null 2>&1 || fail "未找到 conda，请先安装 Miniconda/Anaconda 并确保 conda 在 PATH 中。"
[ -f pyproject.toml ] || fail "当前目录缺少 pyproject.toml，请在项目根目录运行本脚本。"

if conda env list | awk 'NF && $1 !~ /^#/ {print $1}' | grep -qx "$ENV_NAME"; then
  fail "conda 环境 ${ENV_NAME} 已存在。请先执行：conda env remove -n ${ENV_NAME}，或用 ENV_NAME=其它名称 运行。"
fi

info "创建 conda 环境 ${ENV_NAME}（Python ${PYTHON_VERSION}）"
conda create -y -n "$ENV_NAME" "python=${PYTHON_VERSION}"

info "安装 pip 与项目依赖（editable + dev）"
run_in_env python -m pip install --upgrade pip
run_in_env python -m pip install -e ".[dev]"

info "检查 CLI 入口"
run_in_env sage-daily --help >/dev/null

info "静态检查：ruff check"
run_in_env ruff check .

info "静态检查：ruff format --check"
run_in_env ruff format --check .

info "单元测试：pytest"
run_in_env python -m pytest

info "离线演示：sage-daily demo --date ${DEMO_DATE}"
run_in_env sage-daily demo --date "$DEMO_DATE"

cat <<EOF

安装与自检完成。

  conda activate ${ENV_NAME}
  cd ${SCRIPT_DIR}
  sage-daily demo --date ${DEMO_DATE}

使用真实模型前，请自行在 shell 中设置 SAGE_CODEX_API_KEY（脚本不读取 .env，也不会写入密钥）。
EOF
