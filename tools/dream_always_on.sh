#!/usr/bin/env bash
# dream_always_on.sh — Always-On 零消耗待机 + 阈值/定时唤醒入口（编排逻辑位于 dream_run.py）。
set -euo pipefail

export PATH="${PATH:+${PATH}:}/opt/homebrew/bin:$HOME/.local/bin:$HOME/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KB_DIR="$(python3 "$SCRIPT_DIR/dream_config.py" --kb-dir)"
export KB_DIR

# 先 source 函数定义再 set -a，避免 Bash 3.2 导出 BASH_FUNC_dream_load_env%%
# shellcheck source=dream_env.sh
source "$SCRIPT_DIR/dream_env.sh"
set -a
dream_load_env "$KB_DIR/.dream/always-on.env"
set +a

export DREAM_SCRIPT_DIR="$SCRIPT_DIR"
export DREAM_ENV_LOADED=1
exec python3 "$SCRIPT_DIR/dream_run.py" "$@"
