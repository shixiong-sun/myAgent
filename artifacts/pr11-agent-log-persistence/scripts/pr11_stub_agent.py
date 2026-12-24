#!/usr/bin/env python3
"""PR #11 可观测 stub Agent：按 prompt 中的 PR11[...] 指令输出多行 stdout / stderr。

指令示例（写进子任务 description，会进入 prompt）：
    PR11[tag=A,lines=6,stderr=3,exit=0,interval=0,pre=0]
"""

from __future__ import annotations

import json
import os
import re
import sys
import time


def main() -> None:
    joined = " ".join(sys.argv[1:])
    log_path = os.environ.get("PR11_STUB_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": sys.argv[1:]}, ensure_ascii=False) + "\n")
    match = re.search(r"PR11\[([^\]]*)\]", joined)
    spec: dict[str, str] = {}
    if match:
        for part in match.group(1).split(","):
            if "=" in part:
                key, value = part.split("=", 1)
                spec[key.strip()] = value.strip()
    tag = spec.get("tag", "TAG")
    lines = int(spec.get("lines", "4"))
    stderr_lines = int(spec.get("stderr", "2"))
    exit_code = int(spec.get("exit", "0"))
    interval = float(spec.get("interval", "0"))
    pre = float(spec.get("pre", "0"))
    if pre > 0:
        time.sleep(pre)
    for index in range(1, lines + 1):
        print(f"STDOUT[{tag}] line {index}", flush=True)
        if interval > 0:
            time.sleep(interval)
    for index in range(1, stderr_lines + 1):
        print(f"STDERR[{tag}] err {index}", file=sys.stderr, flush=True)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
