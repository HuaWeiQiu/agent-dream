#!/usr/bin/env bash
# dream_env.sh — 被 dream_always_on.sh / dream_gate.sh source 的共享环境加载器（不单独执行）。
#
# 优先级：命令行环境变量 > $KB_DIR/.dream/always-on.env > tools/dream_config.py 默认值。
# env 文件约定用 `: "${KEY:=value}"` 写法（bootstrap 模板与面板回写都是如此），此时天然满足上述优先级；
# 但若用户手写成普通赋值 `MIN_HOURS=20`，会覆盖调用方显式传入的值（如 always_on 以 MIN_HOURS=0
# 调 dream_gate.sh export）。这里在 source 前快照 dream_config.py --keys 列出的变量，source 后恢复。
#
# 用法（调用方需已设置 SCRIPT_DIR 与 KB_DIR，且处于 set -euo pipefail 下亦安全）：
#   source "$SCRIPT_DIR/dream_env.sh"; dream_load_env "$KB_DIR/.dream/always-on.env"

dream_load_env() {
  local env_file="$1"
  local keys explicit="" k isset v defaults
  keys="$(python3 "$SCRIPT_DIR/dream_config.py" --keys)"
  for k in $keys; do
    eval "isset=\${$k+x}"
    if [ -n "$isset" ]; then
      eval "v=\$$k"
      explicit="$explicit $k=$(printf '%q' "$v")"
    fi
  done
  if [ -f "$env_file" ]; then
    # shellcheck disable=SC1090
    source "$env_file"
  fi
  if [ -n "$explicit" ]; then
    eval "$explicit"
  fi
  # 先取输出再 eval：`eval "$(cmd)"` 在 set -e 下会吞掉 cmd 的失败
  defaults="$(python3 "$SCRIPT_DIR/dream_config.py" --shell)"
  eval "$defaults"
}
