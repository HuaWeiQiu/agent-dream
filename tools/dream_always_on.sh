#!/usr/bin/env bash
# dream_always_on.sh — Always-On 零消耗待机 + 阈值/定时唤醒 Dream 入口启动器。
#
# 用法：
#   dream_always_on.sh              # 正常唤醒（预检 -> 导出 -> 蒸馏 -> 校验 -> mark-done -> reindex）
#   dream_always_on.sh --dry-run    # 零 token 预检，只输出 WOULD_RUN / IDLE，不写文件
#   dream_always_on.sh --force      # 跳过 MIN_HOURS 间隔限制，但保留锁、阈值与预算上限
#   dream_always_on.sh --status         # 查看上次自动运行状态、pending 队列、熔断与 launchd 状态
#   dream_always_on.sh --reset-breaker  # 手动重置连续失败熔断器并清零失败计数
#
# 本启动器仅负责 PATH、KB_DIR 解析及加载 always-on.env（优先级：命令行 > always-on.env > dream_config.py），
# 全部阶段编排状态机位于同目录 tools/dream_run.py（纯 Python 3.9+ 标准库，消除 Bash 边读边执行风险）。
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
