"""测试公共配置与假模型 / 假执行器。

关键技巧：把 LLM 替换掉
    测试不该花钱、也不该依赖网络。这里用 FakeLLM 冒充 DeepSeek，
    根据「系统提示词」判断该返回什么（意图 JSON / 方案 JSON / 汇报文本）。
    只要提示词模板不变，这个假模型就一直有效。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage

PLAN_JSON: dict[str, Any] = {
    "title": "Mac 系统状态检查",
    "summary": "检查系统概况与磁盘占用",
    "steps": [
        {
            "seq": 1,
            "title": "采集系统概况",
            "capability": "system.info",
            "parameters": {},
            "expected_output": "CPU、内存、系统版本",
            "risk": "low",
        },
        {
            "seq": 2,
            "title": "查看磁盘使用率",
            "capability": "disk.usage",
            "parameters": {"path": "/"},
            "expected_output": "磁盘使用百分比",
            "risk": "low",
        },
    ],
    "estimated_seconds": 10,
    "risk": "low",
    "risk_notes": [],
}

SUBTASK_JSON: dict[str, Any] = {
    "subtasks": [
        {
            "id": "s1",
            "title": "分析现状",
            "description": "阅读相关代码与系统信息，给出分析结论",
            "capability": "code_analysis",
            "depends_on": [],
            "requires_approval": False,
        },
        {
            "id": "s2",
            "title": "实现改动",
            "description": "根据分析结论完成改动并交付文件路径",
            "capability": "code_edit",
            "depends_on": ["s1"],
            "requires_approval": False,
        },
    ]
}

SYSTEM_INFO_STDOUT = (
    "主机名：test-mac\n"
    "OS：Darwin 23.6.0（arm64）\n"
    "CPU：arm，8 个逻辑核心\n"
    "内存：总计 8.0 GB，可用约 3.2 GB\n"
)

DISK_STDOUT = (
    "Filesystem      Size   Used  Avail Capacity  Mounted on\n"
    "/dev/disk3s1s1  234Gi  120Gi  48Gi    72%   /\n"
)


class FakeLLM:
    """冒充 ChatOpenAI：只实现 ainvoke，按系统提示词分流回答。"""

    def __init__(
        self,
        plan_json: dict[str, Any] | None = None,
        memories: list[dict[str, str]] | None = None,
        subtask_json: dict[str, Any] | None = None,
    ) -> None:
        self.plan_json = plan_json or PLAN_JSON
        self.subtask_json = subtask_json or SUBTASK_JSON
        self.memories = memories or []
        self.calls: list[str] = []
        self.user_messages: list[str] = []
        # 每次调用收到的全部消息内容（按顺序），用来验证「历史有没有带上」
        self.batches: list[list[str]] = []

    async def astream(self, messages: list[Any]) -> AsyncIterator[AIMessage]:
        """冒充 ChatOpenAI.astream：把同一份回答切成三块吐出来。

        流式用例必须走这条：只实现 ainvoke 的假模型会让 /chat/stream
        走进 except 分支，测试看着通过但流式其实没跑。
        """
        reply = await self.ainvoke(messages)
        text = str(getattr(reply, "content", reply))
        step = max(1, len(text) // 3)
        for start in range(0, len(text), step):
            yield AIMessage(content=text[start : start + step])

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        system = str(getattr(messages[0], "content", ""))
        user = str(getattr(messages[-1], "content", ""))
        self.calls.append(system[:20])
        self.user_messages.append(user)
        self.batches.append([str(getattr(m, "content", "")) for m in messages])

        if "意图分类器" in system:
            return AIMessage(content='{"intent": "execute_task", "reason": "需要读取本机数据"}')
        if "记忆提取器" in system:
            return AIMessage(content=json.dumps({"memories": self.memories}, ensure_ascii=False))
        # 注意顺序：「子任务规划器」里包含「任务规划器」，必须先判断
        if "子任务规划器" in system:
            return AIMessage(
                content=json.dumps(self.subtask_json, ensure_ascii=False)
            )
        if "任务规划器" in system:
            return AIMessage(content=json.dumps(self.plan_json, ensure_ascii=False))
        if "汇总报告" in system:
            return AIMessage(
                content=(
                    "## 总体结论\n任务已完成。\n\n"
                    "## 执行时间线\n（见结构化数据）\n\n"
                    "## 各 Agent 结果要点\n- 已完成\n\n"
                    "## 改动文件\n- 无\n\n"
                    "## 未解决与失败项\n- 无\n\n"
                    "## 建议下一步\n- 无"
                )
            )
        if "汇报" in system:
            return AIMessage(content="系统检查完成：CPU 与内存正常，磁盘剩余 48GB。")
        return AIMessage(content=f"（假模型）你说的是：{user[:40]}")


class ChatOnlyLLM(FakeLLM):
    """意图永远判成 chat 的假模型（测闲聊路径）。"""

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        system = str(getattr(messages[0], "content", ""))
        self.batches.append([str(getattr(m, "content", "")) for m in messages])
        if "意图分类器" in system:
            return AIMessage(content='{"intent": "chat", "reason": "只是聊天"}')
        if "记忆提取器" in system:
            return AIMessage(content=json.dumps({"memories": self.memories}, ensure_ascii=False))
        return AIMessage(content="你好，我是 小小。")


class FakeWebSocket:
    """冒充执行器连接：收到 task.execute 就立刻回一个成功结果。"""

    def __init__(self, fail_capability: str | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_capability = fail_capability

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)
        if data.get("type") != "task.execute":
            return

        from agent.services.registry import registry

        payload = data.get("payload") or {}
        task_id = data.get("task_id") or ""
        seq = int(payload.get("seq", 0))
        capability = payload.get("capability", "")

        if self.fail_capability and capability == self.fail_capability:
            ok, stdout = False, ""
        else:
            ok = True
            stdout = SYSTEM_INFO_STDOUT if capability == "system.info" else DISK_STDOUT

        async def _respond() -> None:
            # 故意 sleep 一下，模拟真实执行器的往返延迟（顺便验证竞态处理）
            await asyncio.sleep(0.01)
            registry.resolve_result(
                task_id,
                seq,
                {
                    "seq": seq,
                    "ok": ok,
                    "exit_code": 0 if ok else 1,
                    "stdout": stdout,
                    "stderr": "" if ok else "模拟失败",
                    "duration_ms": 12,
                    "evidence": [{"kind": "stdout", "content": stdout}],
                },
                # 真实链路上这个参数来自「已认证的连接身份」，假执行器就是 mac_test
                device_id="mac_test",
            )

        asyncio.create_task(_respond())


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """所有异步测试统一跑 asyncio 后端。"""
    return "asyncio"


def write_cli_agents_config(tmp_path: Any, *, claude_binary: str = "claude") -> Any:
    """写一份「本机执行」版的 agents 配置，返回它的路径。

    仓库默认 config/agents.yaml 是**云端视角**（claude_code 等都是 adapter_type: host），
    因为真实部署里云端没有 claude/codex/hermes，必须转给 Mac 执行。
    但单测/集成测试里的进程本身就扮演「执行机」：需要真子进程或假适配器的用例
    必须把 AGENT_CONFIG_PATH 指向这份 cli 版本，否则想表达的场景会被路由成 host 而失败。
    """
    import yaml

    path = tmp_path / "agents_cli.yaml"
    config = {
        "agents": [
            {
                "id": "claude_code",
                "name": "Claude Code",
                "adapter_type": "cli",
                "capabilities": [
                    "code_edit",
                    "code_analysis",
                    "code_review",
                    "code_testing",
                    "repo_operations",
                ],
                "config": {
                    "command": [
                        claude_binary,
                        "-p",
                        "{prompt}",
                        "--output-format",
                        "json",
                    ]
                },
                "max_concurrency": 1,
                "timeout_seconds": 900,
            },
            {
                "id": "codex",
                "name": "Codex",
                "adapter_type": "cli",
                "capabilities": ["code_edit", "code_analysis", "code_testing"],
                "config": {"command": ["codex", "exec", "{prompt}"]},
                "max_concurrency": 1,
                "timeout_seconds": 900,
            },
            {
                "id": "hermes",
                "name": "Hermes",
                "adapter_type": "cli",
                "capabilities": [
                    "general_task",
                    "research",
                    "documentation",
                    "code_analysis",
                ],
                "config": {"command": ["hermes", "-p", "{prompt}"], "bash_args": []},
                "max_concurrency": 2,
                "timeout_seconds": 900,
            },
            {
                "id": "mac_host",
                "name": "Mac 本机执行器",
                "adapter_type": "host",
                "capabilities": [
                    "system_info",
                    "shell_run",
                    "file_operations",
                    "disk_usage",
                ],
                "config": {},
                "max_concurrency": 2,
                "timeout_seconds": 300,
            },
        ]
    }
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def legacy_orchestrator_mode(monkeypatch: pytest.MonkeyPatch) -> Any:
    """既有用例都按 local 链路断言；agents 模式用例自己覆盖这个环境变量。

    生产默认是 agents（settings 里），但旧测试的断言、假执行器都是围绕
    task_steps 写的。测试默认跑 local，既保护旧链路回归，
    也让新链路的用例必须显式声明模式，避免「以为在测 A 其实测了 B」。
    """
    monkeypatch.setenv("ORCHESTRATOR_MODE", "local")
    # 健康巡检在测试里关掉：它会在启动时立刻探一次，和假设备注册抢时序
    monkeypatch.setenv("HEALTH_CHECK_INTERVAL_SECONDS", "0")
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    """把工作流里的 build_llm 换成假模型。"""
    llm = FakeLLM()
    monkeypatch.setattr("agent.workflow.nodes.build_llm", lambda *a, **k: llm)
    monkeypatch.setattr("agent.workflow.report.build_llm", lambda *a, **k: llm)
    monkeypatch.setattr("agent.workflow.planner.build_llm", lambda *a, **k: llm)
    monkeypatch.setattr("agent.workflow.aggregator.build_llm", lambda *a, **k: llm)
    return llm


@pytest.fixture
def chat_only_llm(monkeypatch: pytest.MonkeyPatch) -> ChatOnlyLLM:
    """把 build_llm 换成「只会聊天」的假模型。"""
    llm = ChatOnlyLLM()
    monkeypatch.setattr("agent.workflow.nodes.build_llm", lambda *a, **k: llm)
    monkeypatch.setattr("agent.workflow.report.build_llm", lambda *a, **k: llm)
    return llm
