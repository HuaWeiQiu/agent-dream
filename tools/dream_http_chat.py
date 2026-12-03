#!/usr/bin/env python3
# dream_http_chat.py — http runner 的最小 OpenAI 兼容客户端（organizer 专用）。
#
# 为什么单独一个文件：bash 里嵌 python heredoc 会被 zsh/bash 引号规则反复咬；
# 且这里要处理 stdin 读取 + JSON 组装 + 错误分类，独立文件可测。
#
# 用法：printf '%s' "$prompt" | python3 dream_http_chat.py --url URL --key K --model M --timeout 600
# 退出码：0 成功（stdout 只有正文）；1 HTTP/网络错误；2 参数缺失。
# 兼容 python3.9+，零第三方依赖。

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Optional


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--key", default="")
    ap.add_argument("--model", required=True)
    ap.add_argument("--timeout", type=float, default=600.0)
    a = ap.parse_args(argv)
    if not a.model:
        print("http runner requires a model", file=sys.stderr)
        return 2
    prompt = sys.stdin.read()
    if not prompt.strip():
        print("http runner got empty prompt", file=sys.stderr)
        return 2
    body = json.dumps(
        {"model": a.model, "messages": [{"role": "user", "content": prompt}], "stream": False}
    ).encode("utf-8")
    req = urllib.request.Request(a.url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if a.key:
        req.add_header("Authorization", "Bearer " + a.key)
    try:
        with urllib.request.urlopen(req, timeout=a.timeout) as r:
            d = json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        detail = e.read()[:300]
        print(f"HTTP {e.code}: {detail!r}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"http error: {e}", file=sys.stderr)
        return 1
    msg = (d.get("choices") or [{}])[0].get("message") or {}
    c = msg.get("content")
    if isinstance(c, list):  # 部分网关 content 为分段 list
        c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
    if not c:
        print("http runner: empty content in response", file=sys.stderr)
        return 1
    sys.stdout.write(c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
