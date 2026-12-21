#!/usr/bin/env python3
"""可控假 Agent：被适配器测试当作真实子进程拉起。

支持：
    --sleep 秒数        先睡再输出（测超时/取消）
    --exit 退出码       控制非零退出
    --lines N           打印 N 行纯文本
    --chars N           打印 N 个字符（自动分块，避免单行过长）
    --stderr-lines N    往 stderr 打 N 行
    --json              输出 JSON（claude/codex 名字被直接调用时自动模拟对应格式）
    --read-stdin        从 stdin 读 prompt（测无占位符模板）

环境变量 FAKE_AGENT_ECHO_ARGS=1 时，直接把收到的 argv 以 JSON 打印出来并退出，
用于验证适配器把 writes_args / --permission-mode 等参数透传给了子进程。
环境变量 FAKE_AGENT_DEFAULT_SLEEP 可给所有实例一个默认真实耗时（秒），
端到端测试用它让「订阅 SSE 之后再批准」不会撞上任务瞬间结束的竞态。

通过符号链接命名为 claude / codex 时，会分别输出对应 CLI 的假结果格式。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

JSON_ERROR_ENV = "FAKE_AGENT_JSON_ERROR"
ECHO_ARGS_ENV = "FAKE_AGENT_ECHO_ARGS"
DEFAULT_SLEEP_ENV = "FAKE_AGENT_DEFAULT_SLEEP"
# B3：claude JSON 里的 modelUsage 键（逗号分隔的模型名），以及往 stderr 写的告警文本。
CLAUDE_MODELS_ENV = "FAKE_CLAUDE_MODELS"
CLAUDE_STDERR_ENV = "FAKE_CLAUDE_STDERR"


def main() -> None:
    """按参数输出内容并以指定退出码退出。"""
    invoked_name = Path(sys.argv[0]).name
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("-p", "--prompt", default="")
    try:
        default_sleep = float(os.environ.get(DEFAULT_SLEEP_ENV) or 0.0)
    except ValueError:
        default_sleep = 0.0
    parser.add_argument("--sleep", type=float, default=default_sleep)
    parser.add_argument("--exit", dest="exit_code", type=int, default=0)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--lines", type=int, default=1)
    parser.add_argument("--chars", type=int, default=0)
    parser.add_argument("--stderr-lines", type=int, default=0)
    parser.add_argument("--read-stdin", action="store_true")
    parser.add_argument("--ignore-sigterm", action="store_true")
    parser.add_argument("--spawn-child-marker", default="")
    args, _unknown = parser.parse_known_args()

    if args.ignore_sigterm:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)

    if args.spawn_child_marker:
        marker = Path(args.spawn_child_marker)
        child_code = (
            "import signal, time; from pathlib import Path; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "time.sleep(1.0); "
            f"Path({str(marker)!r}).write_text('survived', encoding='utf-8')"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(f"spawned child pid={child.pid}", flush=True)

    if os.environ.get(ECHO_ARGS_ENV) == "1":
        # 参数透传测试：原样回显收到的 argv（不模拟任何 CLI 输出格式）
        print(json.dumps({"argv": sys.argv[1:]}, ensure_ascii=False))
        sys.exit(args.exit_code)

    prompt = args.prompt
    if args.read_stdin:
        prompt = sys.stdin.read()

    if args.sleep > 0:
        time.sleep(args.sleep)

    if invoked_name == "claude":
        _print_claude_result(prompt)
    elif invoked_name == "codex":
        print("第一段：准备完毕\n\n最终结果：codex 已完成任务")
    elif args.json:
        print(
            json.dumps(
                {"status": "completed", "output": f"JSON 假结果：{prompt}"},
                ensure_ascii=False,
            )
        )
    else:
        _print_lines(prompt, args.lines)

    if args.chars > 0:
        _print_chars(args.chars)

    for index in range(args.stderr_lines):
        print(f"错误第 {index + 1} 行", file=sys.stderr)

    sys.exit(args.exit_code)


def _print_claude_result(prompt: str) -> None:
    """模拟 claude --output-format json 的单行 JSON 结果。"""
    subtype = (
        "error_max_turns"
        if os.environ.get(JSON_ERROR_ENV) == "1"
        else "success"
    )
    payload: dict[str, object] = {
        "type": "result",
        "subtype": subtype,
        "result": f"claude 假结果：{prompt}",
        "session_id": "sess_fake_001",
        "is_error": subtype.startswith("error"),
        "duration_ms": 12,
        "total_cost_usd": 0.001,
    }
    models = [m.strip() for m in os.environ.get(CLAUDE_MODELS_ENV, "").split(",") if m.strip()]
    if models:
        payload["modelUsage"] = {model: {"inputTokens": 12079} for model in models}
    print(json.dumps(payload, ensure_ascii=False))
    warning = os.environ.get(CLAUDE_STDERR_ENV)
    if warning:
        print(warning, file=sys.stderr)


def _print_lines(prompt: str, count: int) -> None:
    """打印若干行纯文本。"""
    for index in range(count):
        print(f"第 {index + 1} 行输出：{prompt}")


def _print_chars(count: int) -> None:
    """打印指定数量字符，每 1000 字符一行。"""
    chunk = "x" * 1000
    remaining = count
    while remaining > 0:
        piece = chunk[:remaining]
        print(piece)
        remaining -= len(piece)


if __name__ == "__main__":
    main()
