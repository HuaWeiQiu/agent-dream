#!/usr/bin/env bash
# dream_env.sh — 共享环境加载器（命令行环境变量 > always-on.env > dream_config.py 默认值）。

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
  [ -n "$explicit" ] && eval "$explicit"
  defaults="$(python3 "$SCRIPT_DIR/dream_config.py" --shell)"
  eval "$defaults"
}
