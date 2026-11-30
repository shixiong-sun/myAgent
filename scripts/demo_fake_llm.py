#!/usr/bin/env python3
"""演示用 OpenAI 兼容假模型（只服务 scripts/demo_orchestrator.sh）。

为什么需要它：演示脚本要跑通「ask → approve → watch → report」，
但 ask 会调用规划模型。为了不花钱、不依赖网络，这里起一个本地
``/v1/chat/completions`` 端点，按系统提示词返回意图、子任务 DAG 和汇总报告。
真正的 Agent 也全部是 tests/fakes/fake_agent.py，没有任何真实外部调用。
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# 意图分类：必须走 execute_task，才会创建任务并进入审批。
INTENT_REPLY = '{"intent": "execute_task", "reason": "演示需要拆解并调度子任务"}'

# 子任务规划：两个串行子任务，能力分别匹配 config/agents_demo.yaml 的两个假 Agent。
SUBTASK_REPLY = json.dumps(
    {
        "subtasks": [
            {
                "id": "s1",
                "title": "分析仓库现状",
                "description": "阅读仓库结构与配置，给出可执行的改进点",
                "capability": "code_analysis",
                "depends_on": [],
                "requires_approval": False,
            },
            {
                "id": "s2",
                "title": "整理下一步建议",
                "description": "根据分析结论整理下一步建议并写入报告",
                "capability": "general_task",
                "depends_on": ["s1"],
                "requires_approval": False,
            },
        ]
    },
    ensure_ascii=False,
)

# 汇总报告：固定六个段落 + 3 条要点，方便演示通知/摘要提取。
REPORT_REPLY = """## 总体结论
共 2 个子任务，全部成功；演示链路（规划 → 审批 → 调度 → 汇总）已跑通。

## 执行时间线
| 序号 | 子任务 | Agent | 状态 | 耗时 |
| --- | --- | --- | --- | --- |
| 1 | 分析仓库现状 | demo_claude | 成功 | 0.1 秒 |
| 2 | 整理下一步建议 | demo_codex | 成功 | 0.1 秒 |

## 各 Agent 结果要点
- 演示 Claude 完成代码分析：确认仓库结构清晰，配置入口集中。
- 演示 Codex 完成整理：给出两条可执行的下一步建议。
- 两个子任务按依赖顺序成功执行，没有失败或超时。

## 改动文件
- 无（演示只读，不修改文件）

## 未解决与失败项
- 无

## 建议下一步
- 用 xiaoxiao agents show demo_claude 查看 Agent 详情。
- 把 config/agents_demo.yaml 换成真实 Agent 配置后再跑一次。
"""


def _reply_for(system: str) -> str:
    """按系统提示词分流，返回对应的假模型内容。"""
    if "意图分类器" in system:
        return INTENT_REPLY
    if "子任务规划器" in system:
        return SUBTASK_REPLY
    if "汇总报告" in system:
        return REPORT_REPLY
    if "记忆提取器" in system:
        return '{"memories": []}'
    return "这是演示用假模型：只负责让调度链路跑通，不提供真实回答。"


def _system_text(messages: Any) -> str:
    """从 OpenAI 请求的 messages 里拼出全部 system 内容。"""
    if not isinstance(messages, list):
        return ""
    parts: list[str] = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            parts.append(str(message.get("content") or ""))
    return "\n".join(parts)


def _completion(content: str, model: str) -> dict[str, Any]:
    """构造一个最小可用的 OpenAI chat.completion 响应。"""
    return {
        "id": "chatcmpl-xiaoxiao-demo",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class _Handler(BaseHTTPRequestHandler):
    """最小 HTTP 处理器：GET /health + POST /v1/chat/completions。"""

    server_version = "XiaoxiaoDemoLLM/1.0"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """健康检查（演示脚本靠它判断假模型是否就绪）。"""
        if self.path.split("?", 1)[0] in {"/health", "/v1/health"}:
            self._send_json({"ok": True})
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """处理 chat.completions 请求。"""
        if not self.path.split("?", 1)[0].endswith("/chat/completions"):
            self._send_json({"error": "not found"}, status=404)
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json({"error": "invalid json"}, status=400)
            return
        if not isinstance(payload, dict):
            self._send_json({"error": "invalid payload"}, status=400)
            return

        system = _system_text(payload.get("messages"))
        reply = _reply_for(system)
        self._send_json(
            _completion(reply, str(payload.get("model") or "demo-model"))
        )

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        """发送 JSON 响应。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """把访问日志写到 stderr（由演示脚本重定向到日志文件）。"""
        sys.stderr.write("[demo-llm] " + (format % args) + "\n")


def main() -> None:
    """启动假模型服务。"""
    parser = argparse.ArgumentParser(description="演示用 OpenAI 兼容假模型")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), _Handler)
    print(f"演示假模型已启动：http://{args.host}:{args.port}/v1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - Ctrl+C 正常退出
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
