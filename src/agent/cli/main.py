"""小小 终端客户端（Typer + Rich）。

用法：
    xiaoxiao ask "检查一下我的 Mac 系统状态"
    xiaoxiao approve task_xxx
    xiaoxiao show task_xxx
    xiaoxiao tasks
    xiaoxiao devices
    xiaoxiao agents       # Agent 注册表（show/health/enable/disable）
    xiaoxiao subtasks TASK_ID   # 子任务与依赖
    xiaoxiao runs [TASK_ID]     # Agent 运行记录
    xiaoxiao report TASK_ID     # 汇总报告（Markdown）
    xiaoxiao serve        # 顺手把云端 API 跑起来
    xiaoxiao executor     # 顺手把本地执行器跑起来

设计取舍：CLI 只做 HTTP 客户端，所有判断都在云端。
这样手机 App 接进来时，用的是同一套接口，不用在客户端里复制业务逻辑。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.tree import Tree

from agent.config.settings import get_settings

app = typer.Typer(add_completion=False, help="小小 命令行客户端")
console = Console()

# Agent 注册表命令组：直接 `xiaoxiao agents` = 列表
agents_app = typer.Typer(help="Agent 注册中心（列表 / 详情 / 健康 / 启停）")
app.add_typer(agents_app, name="agents")

# 调度台命令组：直接 `xiaoxiao dispatch` = 列表
dispatch_app = typer.Typer(help="调度台（任务卡：列表 / 登记 / 认领 / 交卡）")
app.add_typer(dispatch_app, name="dispatch")

# 任务终态：watch 看到这些状态就退出
_TERMINAL_TASK_STATUSES = {"succeeded", "partial", "failed", "rejected", "cancelled"}

# 状态值 → 中文（与后端报告口径保持一致，CLI 不直接展示英文枚举）
_TASK_STATUS_LABELS = {
    "pending": "待处理",
    "planning": "规划中",
    "awaiting_approval": "待审批",
    "approved": "已批准",
    "running": "执行中",
    "aggregating": "汇总中",
    "verifying": "验证中",
    "succeeded": "成功",
    "partial": "部分成功",
    "failed": "失败",
    "rejected": "已拒绝",
    "cancelled": "已取消",
}
_SUBTASK_STATUS_LABELS = {
    "pending": "待执行",
    "ready": "就绪",
    "assigned": "已分配",
    "running": "执行中",
    "completed": "成功",
    "failed": "失败",
    "timeout": "超时",
    "cancelled": "已取消",
    "blocked": "被阻塞",
}
_STATUS_COLORS = {
    "succeeded": "green",
    "completed": "green",
    "partial": "yellow",
    "running": "cyan",
    "aggregating": "cyan",
    "awaiting_approval": "yellow",
    "blocked": "yellow",
    "failed": "red",
    "timeout": "red",
    "rejected": "red",
    "cancelled": "red",
}


class XiaoxiaoHTTPClient(httpx.Client):
    """带「连不上云端」友好提示的客户端。

    没有服务在跑时，httpx 会抛 ConnectError 并打印几十行 traceback —— 对使用者毫无信息量。
    这里拦下来，直接告诉对方该先跑哪条命令。
    """

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        """发送请求；连接失败时打印可执行的下一步并退出。"""
        try:
            return super().send(request, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            console.print(
                f"[red]连不上云端[/red]：{get_settings().api_base_url}\n"
                "先在另一个终端启动服务： [bold]xiaoxiao serve[/bold]\n"
                "[dim]（本地执行器另外需要： xiaoxiao-executor）[/dim]"
            )
            raise typer.Exit(code=1) from exc


def _client() -> httpx.Client:
    """构造带令牌的 HTTP 客户端。

    trust_env=False：不读 HTTP_PROXY / ALL_PROXY 等环境变量。
    本机 API 走 127.0.0.1，如果被系统代理（Clash 之类）劫走会收到莫名的 502。
    """
    settings = get_settings()
    headers: dict[str, str] = {}
    token = settings.api_token.get_secret_value()
    if token:
        headers["X-API-Token"] = token
    return XiaoxiaoHTTPClient(
        base_url=settings.api_base_url, headers=headers, timeout=120.0, trust_env=False
    )


def _fail(response: httpx.Response) -> None:
    """统一处理错误响应：打印后退出。"""
    try:
        detail = response.json().get("detail", response.text)
    except Exception:  # noqa: BLE001
        detail = response.text
    console.print(f"[red]请求失败 {response.status_code}[/red]：{detail}")
    raise typer.Exit(code=1)


def _status_text(status: str, labels: dict[str, str]) -> str:
    """把状态值渲染成带颜色的中文文本。"""
    label = labels.get(status, status or "-")
    color = _STATUS_COLORS.get(status, "dim")
    return f"[{color}]{label}[/{color}]"


def _format_time(value: Any) -> str:
    """把 ISO 时间截成「MM-DD HH:MM」；空值显示 -。"""
    if not value:
        return "-"
    text = str(value).replace("T", " ")
    return text[:16]


def _print_plan(plan: dict[str, Any]) -> None:
    """把方案渲染成一个表格 + 风险说明。"""
    table = Table(title=f"执行方案：{plan.get('title', '')}", show_lines=False)
    table.add_column("#", width=3, justify="right")
    table.add_column("步骤", overflow="fold")
    table.add_column("能力", style="cyan", no_wrap=True)
    table.add_column("风险", width=6)

    for step in plan.get("steps", []):
        table.add_row(
            str(step.get("seq", "")),
            step.get("title", ""),
            step.get("capability", ""),
            step.get("risk", "low"),
        )
    console.print(table)
    console.print(
        f"[dim]{plan.get('summary', '')}｜预计 {plan.get('estimated_seconds', 0)} 秒"
        f"｜整体风险 {plan.get('risk', 'low')}[/dim]"
    )
    for note in plan.get("risk_notes", []) or []:
        console.print(f"[yellow]⚠ {note}[/yellow]")


def _print_task(task: dict[str, Any]) -> None:
    """打印任务详情。"""
    console.print(
        Panel.fit(
            f"[bold]{task.get('title', '')}[/bold]\n"
            f"状态：{task.get('status')}｜风险：{task.get('risk_level')}｜设备：{task.get('device_id') or '-'}",
            title=f"任务 {task.get('id')}",
        )
    )

    steps = task.get("steps") or []
    if steps:
        table = Table(title="步骤执行情况", show_lines=False)
        table.add_column("#", width=3, justify="right")
        table.add_column("步骤", overflow="fold")
        table.add_column("状态", width=8)
        table.add_column("退出码", width=6, justify="right")
        table.add_column("耗时", width=8, justify="right")
        for step in steps:
            table.add_row(
                str(step.get("seq")),
                step.get("title", ""),
                step.get("status", ""),
                str(step.get("exit_code")),
                f"{step.get('duration_ms', 0)}ms",
            )
        console.print(table)

    if task.get("report"):
        console.print(Panel(Markdown(task["report"]), title="小小 汇报", border_style="green"))
    if task.get("error"):
        console.print(Panel(task["error"], title="错误", border_style="red"))


@app.command()
def ask(
    message: str = typer.Argument(..., help="你要 小小 做的事，或想聊的话"),
    conversation_id: str | None = typer.Option(None, "--conv", help="续接已有会话"),
) -> None:
    """发一句话给 小小。闲聊会直接回答；需要动手时会先出方案等你批准。"""
    with _client() as client:
        response = client.post(
            "/api/chat", json={"message": message, "conversation_id": conversation_id}
        )
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    # 模型的回复常带 markdown（列表、加粗），用 Markdown 渲染而不是原样打印
    console.print(Panel(Markdown(data.get("reply", "")), title="小小", border_style="blue"))
    if data.get("plan"):
        _print_plan(data["plan"])
        console.print(
            f"\n[bold yellow]需要你批准[/bold yellow]："
            f"xiaoxiao approve {data['task_id']}    （拒绝：xiaoxiao reject {data['task_id']}）"
        )


@app.command()
def tasks(
    limit: int = typer.Option(10, "--limit", "-n", help="返回条数"),
    show_cards: bool = typer.Option(False, "--cards", help="把调度卡也列出来（默认不含）"),
) -> None:
    """列出最近的任务（默认不含调度卡）。"""
    with _client() as client:
        response = client.get(
            "/api/tasks/recent", params={"limit": limit, "include_cards": show_cards}
        )
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if not rows:
        console.print("[dim]还没有任务[/dim]")
        return
    table = Table(title="最近任务")
    table.add_column("任务 ID", style="cyan", no_wrap=True)
    table.add_column("状态", width=16)
    table.add_column("风险", width=6)
    table.add_column("标题", overflow="fold")
    for row in rows:
        table.add_row(row["id"], row["status"], row["risk_level"], row["title"])
    console.print(table)


@app.command()
def show(task_id: str = typer.Argument(..., help="任务 ID")) -> None:
    """查看任务详情。"""
    with _client() as client:
        response = client.get(f"/api/tasks/{task_id}")
        if response.status_code >= 400:
            _fail(response)
        _print_task(response.json())


@app.command()
def approve(
    task_id: str = typer.Argument(..., help="任务 ID"),
    note: str = typer.Option("", "--note", "-m", help="审批意见"),
    watch: bool = typer.Option(True, "--watch/--no-watch", help="批准后自动等待执行结束"),
) -> None:
    """批准方案并执行。"""
    with _client() as client:
        detail = client.get(f"/api/tasks/{task_id}")
        if detail.status_code >= 400:
            _fail(detail)
        plan_hash = str(detail.json().get("plan_hash") or "").strip()
        if not plan_hash:
            console.print("[red]任务缺少方案指纹，拒绝批准。请先重新生成/刷新方案。[/red]")
            raise typer.Exit(code=1)
        response = client.post(
            f"/api/tasks/{task_id}/approve",
            json={"comment": note, "plan_hash": plan_hash},
        )
        if response.status_code >= 400:
            _fail(response)
        console.print(f"[green]{response.json().get('message')}[/green]")

    if watch:
        _watch(task_id)


@app.command()
def reject(
    task_id: str = typer.Argument(..., help="任务 ID"),
    note: str = typer.Option("", "--note", "-m", help="拒绝原因"),
) -> None:
    """拒绝方案。"""
    with _client() as client:
        response = client.post(f"/api/tasks/{task_id}/reject", json={"comment": note})
        if response.status_code >= 400:
            _fail(response)
        console.print(f"[yellow]{response.json().get('message')}[/yellow]")


@app.command()
def cancel(task_id: str = typer.Argument(..., help="任务 ID")) -> None:
    """取消正在执行的任务。"""
    with _client() as client:
        response = client.post(f"/api/tasks/{task_id}/cancel")
        if response.status_code >= 400:
            _fail(response)
        console.print(response.json().get("message", ""))


@app.command()
def watch(task_id: str = typer.Argument(..., help="任务 ID")) -> None:
    """盯着一个任务直到结束（agents 模式显示子任务进度树）。"""
    _watch(task_id)


def _watch(task_id: str, interval: float = 1.5, timeout: int = 300) -> None:
    """轮询任务状态，直到终态或超时。

    agents 模式（有子任务）画子任务进度树；local 模式退回原来的步骤进度显示。
    这样旧任务和旧执行器链路的行为一行没变。
    """
    with _client() as client:
        response = client.get(f"/api/tasks/{task_id}/subtasks")
        if response.status_code >= 400:
            _fail(response)
        if response.json():
            _watch_subtasks(client, task_id, interval, timeout)
        else:
            _watch_steps(client, task_id, interval, timeout)


def _watch_steps(client: httpx.Client, task_id: str, interval: float, timeout: int) -> None:
    """Local 模式：只打印状态变化，结束时打印步骤执行情况。"""
    deadline = time.time() + timeout
    last_status = ""
    while time.time() < deadline:
        response = client.get(f"/api/tasks/{task_id}")
        if response.status_code >= 400:
            _fail(response)
        data = response.json()
        status = data.get("status", "")
        if status != last_status:
            console.print(f"[dim]状态：{status}[/dim]")
            last_status = status
        if status in _TERMINAL_TASK_STATUSES:
            _print_task(data)
            return
        time.sleep(interval)
    console.print("[yellow]等待超时，任务可能还在执行，用 xiaoxiao show 查看[/yellow]")


def _watch_subtasks(client: httpx.Client, task_id: str, interval: float, timeout: int) -> None:
    """Agents 模式：每 interval 秒重画一次子任务进度树，完成即打印报告摘要。"""
    deadline = time.time() + timeout
    last_signature: tuple[Any, ...] | None = None
    while time.time() < deadline:
        task_response = client.get(f"/api/tasks/{task_id}")
        if task_response.status_code >= 400:
            _fail(task_response)
        task_data = task_response.json()

        subtask_response = client.get(f"/api/tasks/{task_id}/subtasks")
        if subtask_response.status_code >= 400:
            _fail(subtask_response)
        rows = subtask_response.json()

        # 状态或耗时变了才重画；非终端（脚本/日志）不刷屏清屏
        signature = (
            task_data.get("status"),
            tuple(
                (row.get("id"), row.get("status"), row.get("agent_id"), row.get("duration"))
                for row in rows
            ),
        )
        if signature != last_signature:
            if console.is_terminal:
                console.clear()
            else:
                console.print(
                    f"[dim]任务状态：{_status_text(str(task_data.get('status') or ''), _TASK_STATUS_LABELS)}[/dim]"
                )
            console.print(_render_subtask_tree(task_id, task_data, rows))
            last_signature = signature

        status = str(task_data.get("status") or "")
        if status in _TERMINAL_TASK_STATUSES:
            _print_report_summary(client, task_id, task_data)
            return
        time.sleep(interval)
    console.print(
        f"[yellow]等待超时，任务可能还在执行[/yellow]：xiaoxiao show {task_id}"
    )


def _render_subtask_tree(
    task_id: str, task_data: dict[str, Any], rows: list[dict[str, Any]]
) -> Tree:
    """把任务 + 子任务渲染成一棵树（状态 / Agent / 耗时）。"""
    status = str(task_data.get("status") or "")
    tree = Tree(
        f"[bold]任务 {task_id}[/bold] · {_status_text(status, _TASK_STATUS_LABELS)}"
    )
    if not rows:
        tree.add("[dim]（还没有子任务）[/dim]")
        return tree

    for row in rows:
        agent = row.get("agent_id") or "未指派"
        duration = row.get("duration") or "—"
        label = (
            f"[bold]{row.get('seq')}. {row.get('title', '')}[/bold] · "
            f"{_status_text(str(row.get('status') or ''), _SUBTASK_STATUS_LABELS)} · "
            f"Agent {agent} · {duration}"
        )
        node = tree.add(label)
        if row.get("requires_approval") and not row.get("approved_at"):
            node.add("[yellow]需要单独审批（手机/API 批准后继续）[/yellow]")
        if row.get("error"):
            node.add(f"[red]{row['error']}[/red]")
    return tree


def _report_brief(markdown: str, limit: int = 700) -> str:
    """从完整报告里提炼「总体结论 + 前 3 条要点」作为摘要。"""
    lines = markdown.splitlines()
    conclusion: list[str] = []
    in_conclusion = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            in_conclusion = "总体结论" in stripped
            continue
        if in_conclusion and stripped:
            conclusion.append(stripped)

    points: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("- ", "* ")) and stripped not in {"- 无", "- （无）"}:
            points.append(stripped)
        if len(points) >= 3:
            break

    parts: list[str] = []
    if conclusion:
        parts.append("\n".join(conclusion))
    if points:
        parts.append("要点：\n" + "\n".join(points))
    text = "\n\n".join(parts) or markdown.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _print_report_summary(
    client: httpx.Client, task_id: str, task_data: dict[str, Any]
) -> None:
    """任务结束后打印报告摘要；报告还没准备好时给出下一步命令。"""
    response = client.get(f"/api/tasks/{task_id}/report")
    if response.status_code == 200:
        markdown = str(response.json().get("markdown") or "")
        console.print(
            Panel(Markdown(_report_brief(markdown)), title="报告摘要", border_style="green")
        )
    else:
        try:
            detail = response.json().get("detail", response.text)
        except Exception:  # noqa: BLE001
            detail = response.text
        console.print(f"[yellow]报告暂不可用[/yellow]：{detail}")
        if task_data.get("error"):
            console.print(Panel(str(task_data["error"]), title="错误", border_style="red"))
    console.print(f"[dim]完整报告：xiaoxiao report {task_id}[/dim]")


@app.command()
def subtasks(task_id: str = typer.Argument(..., help="任务 ID")) -> None:
    """查看一个任务的子任务与依赖关系。"""
    with _client() as client:
        response = client.get(f"/api/tasks/{task_id}/subtasks")
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if not rows:
        console.print(
            "[dim]这个任务没有子任务（local 模式用步骤执行）。[/dim]\n"
            f"用 xiaoxiao show {task_id} 查看步骤。"
        )
        return

    ref = {row["id"]: f"s{row['seq']}" for row in rows}
    table = Table(title=f"子任务：{task_id}", show_lines=False)
    table.add_column("#", width=3, justify="right")
    table.add_column("子任务", overflow="fold")
    table.add_column("状态", width=8)
    table.add_column("Agent", width=14)
    table.add_column("依赖", width=12)
    table.add_column("耗时", width=9, justify="right")
    for row in rows:
        dependencies = "、".join(ref.get(dep, dep) for dep in row.get("dependencies", [])) or "—"
        table.add_row(
            str(row.get("seq")),
            row.get("title", ""),
            _status_text(str(row.get("status") or ""), _SUBTASK_STATUS_LABELS),
            row.get("agent_id") or "未指派",
            dependencies,
            row.get("duration") or "—",
        )
    console.print(table)
    console.print(f"[dim]实时进度：xiaoxiao watch {task_id}[/dim]")


@app.command()
def runs(
    task_id: str | None = typer.Argument(None, help="任务 ID；不传则看最近任务的运行记录"),
    limit: int = typer.Option(20, "--limit", "-n", help="最多显示多少条"),
) -> None:
    """查看 Agent 运行记录（Agent / 尝试 / 状态 / 耗时 / 退出码）。"""
    rows: list[tuple[str, dict[str, Any]]] = []
    with _client() as client:
        if task_id:
            response = client.get(f"/api/tasks/{task_id}/runs")
            if response.status_code >= 400:
                _fail(response)
            rows = [(task_id, item) for item in response.json()]
        else:
            recent = client.get("/api/tasks/recent", params={"limit": max(1, limit)})
            if recent.status_code >= 400:
                _fail(recent)
            for task in recent.json():
                response = client.get(f"/api/tasks/{task['id']}/runs")
                if response.status_code >= 400:
                    _fail(response)
                rows.extend((task["id"], item) for item in response.json())

    if not rows:
        console.print("[dim]还没有运行记录[/dim]")
        return

    # 指定任务时不重复显示任务 ID，把宽度留给子任务标题（80 列终端可读）
    show_task = task_id is None
    table = Table(title="Agent 运行记录", show_lines=False)
    if show_task:
        table.add_column("任务", style="cyan", no_wrap=True)
    table.add_column("子任务", overflow="fold", min_width=10)
    table.add_column("Agent", style="cyan", width=12)
    table.add_column("尝试", width=4, justify="right")
    table.add_column("状态", width=8)
    table.add_column("耗时", width=9, justify="right")
    table.add_column("退出码", width=8, justify="right")
    for owner, row in rows[: max(1, limit)]:
        cells = [
            row.get("subtask_title") or row.get("subtask_id", ""),
            row.get("agent_id", ""),
            str(row.get("attempt", "")),
            _status_text(str(row.get("status") or ""), _SUBTASK_STATUS_LABELS),
            row.get("duration") or "—",
            "-" if row.get("exit_code") is None else str(row.get("exit_code")),
        ]
        if show_task:
            cells.insert(0, owner)
        table.add_row(*cells)
    console.print(table)


@app.command()
def report(task_id: str = typer.Argument(..., help="任务 ID")) -> None:
    """查看多 Agent 汇总报告（Markdown 渲染）。"""
    with _client() as client:
        response = client.get(f"/api/tasks/{task_id}/report")
        if response.status_code == 404:
            try:
                detail = response.json().get("detail", response.text)
            except Exception:  # noqa: BLE001
                detail = response.text
            console.print(
                f"[yellow]{detail}[/yellow]\n"
                f"等任务结束后自动生成：xiaoxiao watch {task_id}"
            )
            raise typer.Exit(code=1)
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    status = str(data.get("status") or "")
    console.print(
        Panel(
            Markdown(str(data.get("markdown") or "")),
            title=f"任务报告 {task_id}（{_TASK_STATUS_LABELS.get(status, status)}）",
            border_style="green",
        )
    )
    structured = data.get("structured") or {}
    if structured:
        console.print(
            f"[dim]子任务 {structured.get('completed_count', 0)}/{structured.get('total', 0)} 成功"
            f"｜改动文件 {len(structured.get('files') or [])} 个"
            f"｜总耗时 {structured.get('total_duration') or '—'}[/dim]"
        )


@app.command()
def logs(task_id: str = typer.Argument(..., help="任务 ID")) -> None:
    """查看任务执行日志。"""
    with _client() as client:
        response = client.get(f"/api/tasks/{task_id}/logs")
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()
    for row in rows:
        console.print(f"[dim]{row.get('time', '')}[/dim] {row.get('level', '')} {row.get('message', '')}")


@app.command()
def overview() -> None:
    """控制中心概览：任务/审批/Agent/设备/自动化/记忆/工具 一次看全。"""
    with _client() as client:
        response = client.get("/api/overview")
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    runtime = data.get("runtime") or {}
    tasks = data.get("tasks") or {}
    agents = data.get("agents") or {}
    devices = data.get("devices") or {}
    automations = data.get("automations") or {}
    memories = data.get("memories") or {}

    uptime = runtime.get("uptime_seconds")
    role = "主副本" if runtime.get("leader") else "从副本"
    lines = [
        f"角色：{role}　运行：{_format_duration(uptime) if uptime is not None else '-'}",
        f"任务：共 {tasks.get('total', 0)}，进行中 {tasks.get('active', 0)}，"
        f"待审批 {len(data.get('approvals') or [])}，失败/部分 {tasks.get('bad', 0)}",
        f"Agent：启用 {agents.get('enabled', 0)}/{agents.get('total', 0)}"
        f"（异常 {agents.get('error', 0)}）",
        f"设备：在线 {devices.get('online', 0)}/{devices.get('total', 0)}",
        f"自动化：启用 {automations.get('enabled', 0)}/{automations.get('total', 0)}　"
        f"记忆：{memories.get('total', 0)}　工具：{(data.get('tools') or {}).get('total', 0)}",
    ]
    console.print(Panel("\n".join(lines), title="控制中心概览"))

    by_status = tasks.get("by_status") or {}
    console.print(
        "状态分布："
        + "　".join(f"{name}={count}" for name, count in by_status.items() if count)
    )

    approvals = data.get("approvals") or []
    if approvals:
        console.print("\n[bold yellow]待审批任务[/bold yellow]")
        for item in approvals:
            console.print(f"· {item['task_id']}　{item.get('user_input') or ''}")


def _format_duration(seconds: float) -> str:
    """秒数转「x 天 x 小时 x 分」，概览只看量级。"""
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分"


@app.command()
def devices() -> None:
    """查看在线执行器与能力。"""
    with _client() as client:
        response = client.get("/api/devices")
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if not rows:
        console.print("[dim]还没有执行器注册过，先跑 xiaoxiao-executor[/dim]")
        return
    for device in rows:
        flag = "[green]在线[/green]" if device.get("online") else "[red]离线[/red]"
        console.print(
            Panel(
                "\n".join(
                    [f"{flag} {device.get('hostname')}（{device.get('platform')}）"]
                    + [
                        f"· {cap['name']}: {cap['description']}"
                        for cap in device.get("capabilities", [])
                    ]
                ),
                title=device.get("device_id", ""),
            )
        )


# ====================================================================
# Agent 注册表
# ====================================================================


def _agent_status_text(agent: dict[str, Any]) -> str:
    """把 enabled/status 组合成带颜色的中文状态。"""
    if not agent.get("enabled"):
        return "[red]已禁用[/red]"
    status = str(agent.get("status") or "unknown")
    color = {
        "online": "green",
        "busy": "yellow",
        "offline": "red",
        "error": "red",
    }.get(status, "dim")
    return f"[{color}]{status}[/{color}]"


def _list_agents(show_all: bool = False) -> None:
    """拉取并打印 Agent 列表。

    Args:
        show_all: 是否包含已禁用的 Agent（默认只看启用的）。
    """
    with _client() as client:
        response = client.get("/api/agents")
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if not show_all:
        rows = [row for row in rows if row.get("enabled")]
    if not rows:
        console.print(
            "[dim]还没有启用的 Agent，检查 config/agents.yaml 后重启服务；"
            "xiaoxiao agents --all 查看全部[/dim]"
        )
        return

    table = Table(title="Agent 注册表")
    table.add_column("Agent ID", style="cyan", no_wrap=True)
    table.add_column("名称", overflow="fold")
    table.add_column("类型", width=6)
    table.add_column("状态", width=10)
    table.add_column("并发", width=6, justify="right")
    table.add_column("最近健康", width=16)
    table.add_column("能力", overflow="fold")
    for row in rows:
        load = row.get("load") or {}
        table.add_row(
            row.get("id", ""),
            row.get("name", ""),
            row.get("adapter_type", ""),
            _agent_status_text(row),
            f"{load.get('running', 0)}/{load.get('max_concurrency', 0)}",
            _format_time(row.get("last_health_at")),
            "、".join(row.get("capabilities", [])),
        )
    console.print(table)
    console.print(
        "[dim]详情：xiaoxiao agents show <id>｜健康：xiaoxiao agents health <id>"
        "｜启停：xiaoxiao agents enable|disable <id>｜含禁用：--all[/dim]"
    )


@agents_app.callback(invoke_without_command=True)
def agents_default(
    ctx: typer.Context,
    show_all: bool = typer.Option(False, "--all", help="包含已禁用的 Agent"),
) -> None:
    """不带子命令时列出 Agent。"""
    if ctx.invoked_subcommand is None:
        _list_agents(show_all=show_all)


@agents_app.command("show")
def agents_show(agent_id: str = typer.Argument(..., help="Agent ID")) -> None:
    """查看 Agent 详情与能力说明。"""
    with _client() as client:
        response = client.get(f"/api/agents/{agent_id}")
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    load = data.get("load") or {}
    console.print(
        Panel.fit(
            f"[bold]{data.get('name', '')}[/bold]（{data.get('id', '')}）\n"
            f"类型：{data.get('adapter_type', '')}｜状态：{_agent_status_text(data)}\n"
            f"负载：{load.get('running', 0)}/{load.get('max_concurrency', 0)}"
            f"｜超时：{data.get('timeout_seconds', 0)} 秒\n"
            f"最近健康检查：{data.get('last_health_at') or '-'}",
            title=f"Agent {data.get('id', '')}",
        )
    )

    descriptions = data.get("capability_descriptions") or {}
    capabilities = data.get("capabilities") or []
    if capabilities:
        table = Table(title="能力", show_lines=False)
        table.add_column("标签", style="cyan", no_wrap=True)
        table.add_column("说明", overflow="fold")
        for name in capabilities:
            table.add_row(name, descriptions.get(name, ""))
        console.print(table)

    if data.get("last_error"):
        console.print(Panel(str(data["last_error"]), title="最近错误", border_style="red"))


@agents_app.command("health")
def agents_health(agent_id: str = typer.Argument(..., help="Agent ID")) -> None:
    """主动检查一个 Agent 是否可用。"""
    with _client() as client:
        response = client.post(f"/api/agents/{agent_id}/health")
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    flag = "[green]正常[/green]" if data.get("ok") else "[red]不可用[/red]"
    console.print(
        f"{flag} {data.get('id')}｜状态：{data.get('status')}"
        f"｜{data.get('detail', '')}\n"
        f"[dim]检查时间：{data.get('last_health_at') or '-'}[/dim]"
    )


@agents_app.command("enable")
def agents_enable(agent_id: str = typer.Argument(..., help="Agent ID")) -> None:
    """启用一个 Agent。"""
    with _client() as client:
        response = client.post(f"/api/agents/{agent_id}/enable")
        if response.status_code >= 400:
            _fail(response)
        data = response.json()
    console.print(f"[green]{data.get('message', '')}[/green]")


@agents_app.command("disable")
def agents_disable(agent_id: str = typer.Argument(..., help="Agent ID")) -> None:
    """禁用一个 Agent（不影响正在跑的运行）。"""
    with _client() as client:
        response = client.post(f"/api/agents/{agent_id}/disable")
        if response.status_code >= 400:
            _fail(response)
        data = response.json()
    console.print(f"[yellow]{data.get('message', '')}[/yellow]")


# ---------------------------------------------------------------- 调度台
# 卡的状态全部由云端推导（services/dispatch_board.py），CLI 只负责展示与转发。
_DISPATCH_STATUS_LABELS: dict[str, str] = {
    "open": "待认领",
    "claimed": "进行中",
    "done": "已交付",
    "failed": "已失败",
}
_DISPATCH_STATUS_STYLES: dict[str, str] = {
    "open": "yellow",
    "claimed": "cyan",
    "done": "green",
    "failed": "red",
}


def _print_cards(rows: list[dict[str, Any]], title: str) -> None:
    """把卡列表打成表；没有卡时给下一步命令，不留空屏。"""
    if not rows:
        console.print(
            f"[dim]{title}：还没有登记任何卡。[/dim]\n"
            "登记一张： [bold]xiaoxiao dispatch new --round R1 --card R1-T1 "
            "--title \"...\" --why \"...\"[/bold]"
        )
        return

    table = Table(title=title, show_lines=False)
    table.add_column("卡", width=8)
    table.add_column("状态", width=8)
    table.add_column("负责人", width=12)
    table.add_column("分支", width=22, overflow="fold")
    table.add_column("时限", width=6, justify="right")
    table.add_column("标题", overflow="fold")
    for row in rows:
        status = str(row.get("status") or "")
        style = _DISPATCH_STATUS_STYLES.get(status, "")
        table.add_row(
            str(row.get("card_id") or "—"),
            f"[{style}]{_DISPATCH_STATUS_LABELS.get(status, status)}[/{style}]" if style else status,
            str(row.get("owner") or row.get("handle") or "—"),
            str(row.get("branch") or "—"),
            f"{row.get('timebox_min') or 0}m",
            str(row.get("title") or ""),
        )
    console.print(table)


@dispatch_app.callback(invoke_without_command=True)
def dispatch_default(
    ctx: typer.Context,
    round_name: str = typer.Option(None, "--round", "-r", help="只看某一轮，例如 R1"),
    as_json: bool = typer.Option(False, "--json", help="输出原始 JSON（给脚本用）"),
) -> None:
    """调度台：不带子命令时等于 `dispatch list`。"""
    if ctx.invoked_subcommand is not None:
        return
    _dispatch_list(round_name=round_name, as_json=as_json)


def _dispatch_list(round_name: str | None = None, as_json: bool = False) -> None:
    params = {"round": round_name} if round_name else None
    with _client() as client:
        response = client.get("/api/dispatch/cards", params=params)
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if as_json:
        console.print_json(data=rows)
        return
    _print_cards(rows, f"调度台（{round_name or '全部轮次'}）")


@dispatch_app.command("list")
def dispatch_list(
    round_name: str = typer.Option(None, "--round", "-r", help="只看某一轮，例如 R1"),
    as_json: bool = typer.Option(False, "--json", help="输出原始 JSON（给脚本用）"),
) -> None:
    """列出任务卡：卡号 / 状态 / 负责人 / 分支 / 时限。"""
    _dispatch_list(round_name=round_name, as_json=as_json)


@dispatch_app.command("new")
def dispatch_new(
    card_id: str = typer.Option(..., "--card", "-c", help="卡号，例如 R1-T3"),
    title: str = typer.Option(..., "--title", "-t", help="一句话说清这张卡做什么"),
    why: str = typer.Option("", "--why", "-w", help="为什么做这张卡（背景）"),
    round_name: str = typer.Option("R1", "--round", "-r", help="轮次，例如 R1"),
    accept: list[str] = typer.Option(
        None, "--accept", "-a", help="验收条件，可重复给多条"
    ),
    timebox: int = typer.Option(60, "--timebox", help="时间盒（分钟）"),
    branch: str = typer.Option("", "--branch", "-b", help="分支名"),
    role: str = typer.Option("", "--role", help="角色（写码 / 审核 / 调度）"),
    handle: str = typer.Option("", "--handle", help="承担者，例如 @clalude"),
) -> None:
    """登记一张任务卡（重复登记同一张卡不会产生第二行）。"""
    payload = {
        "round": round_name,
        "card_id": card_id,
        "title": title,
        "why": why,
        "acceptance": list(accept or []),
        "timebox_min": timebox,
        "branch": branch,
        "role": role,
        "handle": handle,
    }
    with _client() as client:
        response = client.post("/api/dispatch/cards", json=payload)
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    verb = "已登记" if data.get("created") else "已存在，直接复用"
    console.print(
        f"[green]{verb}[/green] {data.get('card_id')}（任务 {data.get('task_id')}）"
        f"  分支：[bold]{data.get('branch') or '—'}[/bold]"
        f"  时限：{data.get('timebox_min')}m"
    )
    console.print(f"[dim]认领：xiaoxiao dispatch claim {data.get('card_id')} --agent <你的名字>[/dim]")


@dispatch_app.command("claim")
def dispatch_claim(
    card_id: str = typer.Argument(..., help="卡号（R1-T1）、任务 ID 或幂等键"),
    agent: str = typer.Option(..., "--agent", "-a", help="谁在认领，例如 claude"),
) -> None:
    """认领一张卡。抢不到时打印当前领取人（不会覆盖别人）。"""
    with _client() as client:
        response = client.post(f"/api/dispatch/cards/{card_id}/claim", json={"agent": agent})
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    console.print(
        f"[green]抢到了[/green] {data.get('card_id')} → {agent}"
        f"  分支：[bold]{data.get('branch') or '—'}[/bold]"
        f"  时限：{data.get('timebox_min')}m"
    )
    console.print(
        f"[dim]交卡：xiaoxiao dispatch report {data.get('card_id')} --agent {agent} "
        "--branch <分支> --file <文件> --gate \"<门禁尾行>\" --problem \"<未解问题>\"[/dim]"
    )


@dispatch_app.command("release")
def dispatch_release(
    card_id: str = typer.Argument(..., help="卡号（R1-T1）、任务 ID 或幂等键"),
    agent: str = typer.Option(..., "--agent", "-a", help="操作人（默认必须是当前领取人）"),
    reason: str = typer.Option(..., "--reason", "-r", help="释放原因（会记进审计）"),
    force: bool = typer.Option(
        False, "--force", help="调度强制释放（领取人已经挂了时用）"
    ),
) -> None:
    """把卡退回「待认领」：领取人挂了或抢错了都靠它，不用手改库。"""
    payload = {"agent": agent, "reason": reason, "force": force}
    headers: dict[str, str] = {}
    if force:
        admin_token = get_settings().dispatch_admin_token.get_secret_value().strip()
        if not admin_token:
            console.print(
                "[red]强制释放需要配置 DISPATCH_ADMIN_TOKEN；普通释放不需要。[/red]"
            )
            raise typer.Exit(code=1)
        headers["X-Dispatch-Admin-Token"] = admin_token
    with _client() as client:
        response = client.post(
            f"/api/dispatch/cards/{card_id}/release",
            json=payload,
            headers=headers or None,
        )
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    console.print(
        f"[green]已释放[/green] {data.get('card_id')} → 待认领"
        f"（第 {data.get('attempts')} 次发放，原认领人记录已留审计）"
    )
    console.print(
        f"[dim]重新认领：xiaoxiao dispatch claim {data.get('card_id')} --agent <你的名字>[/dim]"
    )


@dispatch_app.command("report")
def dispatch_report(
    card_id: str = typer.Argument(..., help="卡号（R1-T1）、任务 ID 或幂等键"),
    agent: str = typer.Option(..., "--agent", "-a", help="交卡人（必须是领取人）"),
    branch: str = typer.Option(..., "--branch", "-b", help="分支名"),
    file: list[str] = typer.Option(None, "--file", "-f", help="改动文件，可重复给多个"),
    gate: list[str] = typer.Option(
        None, "--gate", "-g", help="门禁尾行，可重复给多条（pytest / ruff / mypy）"
    ),
    problem: list[str] = typer.Option(
        None, "--problem", "-p", help="未解问题，可重复给多条；没有就写「无」"
    ),
) -> None:
    """交卡：分支 / 改动文件 / 门禁 / 未解问题，四项齐全才算完成。"""
    if not file:
        console.print("[red]缺少 --file：至少给一个改动文件[/red]")
        raise typer.Exit(code=1)
    if not gate:
        console.print("[red]缺少 --gate：门禁三行必须贴原始尾行[/red]")
        raise typer.Exit(code=1)
    if len(gate) < 3:
        console.print(
            f"[yellow]注意：只给了 {len(gate)} 条门禁，规范要求三行（pytest / ruff / mypy）[/yellow]"
        )

    payload = {
        "agent": agent,
        "branch": branch,
        "files": list(file),
        "gates": list(gate),
        "problems": list(problem or ["无"]),
    }
    with _client() as client:
        response = client.post(f"/api/dispatch/cards/{card_id}/report", json=payload)
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    console.print(f"[green]已交卡[/green] {data.get('card_id')}（{agent}）")
    console.print(
        Panel(
            Markdown(_render_dispatch_report(data)),
            title=f"{data.get('card_id')} 回报",
            border_style="green",
        )
    )


def _render_dispatch_report(card: dict[str, Any]) -> str:
    """把卡上的回报四项渲染成 Markdown（与云端 tasks.report 的排版一致）。"""
    report = dict(card.get("report") or {})
    files = report.get("files") or []
    gates = report.get("gates") or []
    problems = report.get("problems") or []
    lines = [
        f"**分支**：`{report.get('branch') or '—'}`",
        "",
        "**改动文件**",
        *([f"- `{name}`" for name in files] or ["- （无）"]),
        "",
        "**门禁**",
        *([f"- {value}" for value in gates] or ["- （无）"]),
        "",
        "**未解问题**",
        *([f"- {value}" for value in problems] or ["- 无"]),
    ]
    return "\n".join(lines)


@app.command()
def sessions(limit: int = typer.Option(10, "--limit", "-n", help="返回条数")) -> None:
    """列出所有会话（多轮对话的容器）。"""
    with _client() as client:
        response = client.get("/api/conversations", params={"limit": limit})
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if not rows:
        console.print("[dim]还没有会话。用 xiaoxiao chat 新建一个[/dim]")
        return
    table = Table(title="会话列表")
    table.add_column("会话 ID", style="cyan", no_wrap=True)
    table.add_column("标题", overflow="fold")
    table.add_column("消息数", width=7, justify="right")
    table.add_column("创建时间", width=20)
    for row in rows:
        table.add_row(
            row["id"],
            row["title"],
            str(row.get("message_count", 0)),
            (row.get("created_at") or "")[:19].replace("T", " "),
        )
    console.print(table)
    console.print("[dim]续接：xiaoxiao chat --conv <会话ID>[/dim]")


@app.command()
def new(title: str = typer.Argument("终端会话", help="会话标题")) -> None:
    """新建一个会话并打印它的 ID。"""
    with _client() as client:
        response = client.post("/api/conversations", json={"title": title})
        if response.status_code >= 400:
            _fail(response)
        data = response.json()
    console.print(f"[green]已创建会话[/green] {data['id']}（{data['title']}）")
    console.print(f"[dim]进入：xiaoxiao chat --conv {data['id']}[/dim]")


@app.command()
def chat(
    conv: str | None = typer.Option(None, "--conv", "-c", help="续接指定会话 ID"),
    last: bool = typer.Option(False, "--last", "-l", help="续接最近一个会话"),
    title: str = typer.Option("终端会话", "--title", help="新会话标题"),
) -> None:
    """进入交互式会话：多轮对话，出了方案可直接在这里批准。"""
    with _client() as client:
        conversation_id = conv

        # 1) 决定进哪个会话：指定 > 最近 > 新建
        if conversation_id is None and last:
            rows = client.get("/api/conversations", params={"limit": 1}).json()
            if rows:
                conversation_id = rows[0]["id"]

        if conversation_id is None:
            response = client.post("/api/conversations", json={"title": title})
            if response.status_code >= 400:
                _fail(response)
            conversation_id = response.json()["id"]
            console.print(f"[dim]已创建会话 {conversation_id}[/dim]")
        else:
            history = client.get(
                f"/api/conversations/{conversation_id}/messages", params={"limit": 6}
            )
            if history.status_code >= 400:
                _fail(history)
            console.print(f"[dim]续接会话 {conversation_id}[/dim]")
            for row in history.json():
                who = "你" if row["role"] == "user" else "小小"
                console.print(f"[dim]{who}：{row['content'][:70]}[/dim]")

        console.print("[dim]直接输入要说的话；/help 看命令；/exit 退出[/dim]\n")
        last_task: str | None = None

        def handle_slash(line: str) -> bool:
            """处理斜杠命令。返回 False 表示要退出会话。"""
            nonlocal last_task, conversation_id
            parts = line.split()
            cmd = parts[0].lstrip("/").lower()
            arg = parts[1] if len(parts) > 1 else None

            if cmd in {"exit", "quit", "q"}:
                return False
            if cmd == "help":
                console.print(
                    "  /approve [任务ID]  批准方案并执行（默认最近一个）\n"
                    "  /reject  [任务ID]  拒绝方案\n"
                    "  /show    [任务ID]  看任务详情与汇报\n"
                    "  /tasks            最近任务\n"
                    "  /devices          在线执行器\n"
                    "  /remember k=v     记一条长期事实（规划时会自动带上）\n"
                    "  /memories         看长期记忆\n"
                    "  /forget k         删一条记忆\n"
                    "  /remind 10m 喝水  设提醒（10m / 2h / 1d）\n"
                    "  /reminders        看提醒\n"
                    "  /search 关键词    在以前的会话里检索\n"
                    "  /sessions         会话列表\n"
                    "  /switch <会话ID>  切到另一个会话\n"
                    "  /new [标题]       开一个新会话\n"
                    "  /exit             退出"
                )
                return True
            if cmd == "remember":
                # 用原始行切「k=v」，避免值里有空格时被 parts 切碎
                payload_text = line[len("/remember"):].strip()
                if "=" not in payload_text:
                    console.print("[yellow]用法：/remember 键=值[/yellow]")
                    return True
                mem_key, mem_value = payload_text.split("=", 1)
                response = client.post(
                    "/api/memories", json={"key": mem_key.strip(), "value": mem_value.strip()}
                )
                if response.status_code >= 400:
                    console.print(f"[red]记忆失败：{response.json().get('detail')}[/red]")
                    return True
                console.print(f"[green]已记住[/green] {mem_key.strip()} = {mem_value.strip()}")
                return True
            if cmd == "memories":
                rows = client.get("/api/memories").json()
                if not rows:
                    console.print("[dim]还没有任何记忆[/dim]")
                for row in rows:
                    console.print(f"· [cyan]{row['key']}[/cyan] = {row['value']}")
                return True
            if cmd == "forget":
                if not arg:
                    console.print("[yellow]用法：/forget 键[/yellow]")
                    return True
                response = client.delete(f"/api/memories/{arg}")
                if response.status_code >= 400:
                    console.print(f"[red]删除失败：{response.json().get('detail')}[/red]")
                    return True
                console.print(f"[yellow]已忘记[/yellow] {arg}")
                return True
            if cmd == "remind":
                # /remind 10m 喝水 → 第一段是时长，其余是内容
                rest = line[len("/remind"):].strip()
                parts_remind = rest.split(maxsplit=1)
                if len(parts_remind) < 2:
                    console.print("[yellow]用法：/remind 10m 喝水[/yellow]")
                    return True
                try:
                    minutes = _parse_duration(parts_remind[0])
                except typer.BadParameter as exc:
                    console.print(f"[yellow]{exc}[/yellow]")
                    return True
                response = client.post(
                    "/api/reminders",
                    json={"text": parts_remind[1], "due_in_minutes": minutes},
                )
                if response.status_code >= 400:
                    console.print(f"[red]提醒设置失败：{response.json().get('detail')}[/red]")
                    return True
                data = response.json()
                console.print(f"[green]提醒已设置[/green] {_format_due(data.get('due_at'))}｜{parts_remind[1]}")
                return True
            if cmd == "reminders":
                rows = client.get("/api/reminders", params={"include_done": False}).json()
                if not rows:
                    console.print("[dim]没有待推送的提醒[/dim]")
                for row in rows:
                    console.print(f"· {row['id']}  {_format_due(row['due_at'])}  {row['text']}")
                return True
            if cmd == "search":
                rest = line[len("/search"):].strip()
                if not rest:
                    console.print("[yellow]用法：/search 关键词（在以前的会话里找）[/yellow]")
                    return True
                _print_search(client.get("/api/search", params={"q": rest}).json())
                return True
            if cmd == "sessions":
                rows = client.get("/api/conversations", params={"limit": 10}).json()
                for row in rows:
                    mark = "*" if row["id"] == conversation_id else " "
                    console.print(f"{mark} {row['id']}  {row['title']}  （{row['message_count']} 条）")
                return True
            if cmd == "switch":
                if not arg:
                    console.print("[yellow]用法：/switch <会话ID>[/yellow]")
                    return True
                check = client.get(f"/api/conversations/{arg}/messages", params={"limit": 1})
                if check.status_code >= 400:
                    console.print(f"[red]切换失败：{check.json().get('detail')}[/red]")
                    return True
                conversation_id = arg
                console.print(f"[green]已切到会话 {arg}[/green]")
                return True
            if cmd == "new":
                response = client.post("/api/conversations", json={"title": arg or "终端会话"})
                if response.status_code >= 400:
                    _fail(response)
                conversation_id = response.json()["id"]
                last_task = None
                console.print(f"[green]已新建会话 {conversation_id}[/green]")
                return True
            if cmd in {"approve", "a", "ok"}:
                task_id = arg or last_task
                if not task_id:
                    console.print("[yellow]没有待审批的任务[/yellow]")
                    return True
                response = client.post(f"/api/tasks/{task_id}/approve", json={"comment": "终端批准"})
                if response.status_code >= 400:
                    _fail(response)
                console.print(f"[green]{response.json().get('message')}[/green]")
                _watch(task_id)
                return True
            if cmd in {"reject", "r", "no"}:
                task_id = arg or last_task
                if not task_id:
                    console.print("[yellow]没有待审批的任务[/yellow]")
                    return True
                response = client.post(f"/api/tasks/{task_id}/reject", json={"comment": "终端拒绝"})
                if response.status_code >= 400:
                    _fail(response)
                console.print(f"[yellow]{response.json().get('message')}[/yellow]")
                return True
            if cmd in {"show", "s"}:
                task_id = arg or last_task
                if not task_id:
                    console.print("[yellow]还没有任务[/yellow]")
                    return True
                response = client.get(f"/api/tasks/{task_id}")
                if response.status_code >= 400:
                    _fail(response)
                _print_task(response.json())
                return True
            if cmd == "tasks":
                rows = client.get("/api/tasks/recent", params={"limit": 10}).json()
                if not rows:
                    console.print("[dim]还没有任务[/dim]")
                for row in rows:
                    console.print(f"· {row['id']}  [{row['status']}]  {row['title']}")
                return True
            if cmd == "devices":
                rows = client.get("/api/devices").json()
                if not rows:
                    console.print("[dim]没有执行器在线[/dim]")
                for device in rows:
                    flag = "[green]在线[/green]" if device.get("online") else "[red]离线[/red]"
                    names = ", ".join(cap["name"] for cap in device.get("capabilities", []))
                    console.print(f"{flag} {device['device_id']}：{names}")
                return True

            console.print(f"[yellow]未知命令 /{cmd}，/help 看用法[/yellow]")
            return True

        # 2) 对话循环
        while True:
            try:
                line = Prompt.ask("[bold cyan]你[/bold cyan]").strip()
            except (EOFError, KeyboardInterrupt):
                console.print("\n[dim]已退出会话[/dim]")
                return
            if not line:
                continue

            if line.startswith("/"):
                if not handle_slash(line):
                    console.print("[dim]已退出会话[/dim]")
                    return
                continue

            response = client.post(
                "/api/chat", json={"message": line, "conversation_id": conversation_id}
            )
            if response.status_code >= 400:
                _fail(response)
            data = response.json()
            console.print(
                Panel(Markdown(data.get("reply", "")), title="小小", border_style="blue")
            )
            if data.get("plan"):
                last_task = data.get("task_id")
                _print_plan(data["plan"])
                console.print(
                    "[bold yellow]输入 /approve 批准执行，/reject 拒绝，/show 看详情[/bold yellow]"
                )


# ====================================================================
# 长期记忆 / 提醒
# ====================================================================


def _format_due(iso_value: Any) -> str:
    """把服务端返回的 ISO 时间转成本地时区可读形式。"""
    if not iso_value:
        return "-"
    try:
        return datetime.fromisoformat(str(iso_value)).astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return str(iso_value)


def _parse_duration(token: str) -> int:
    """解析 "30m" / "2h" / "1d" / "45"（秒）→ 分钟数。

    为什么要手写：用户口头说「10 分钟后」比输入 ISO 时间自然得多，
    而 CLI 是最常入口，值得把这一步做顺。
    """
    token = token.strip().lower()
    units: dict[str, int | None] = {"m": 1, "h": 60, "d": 1440, "s": None}
    if token and token[-1] in units:
        number, unit = token[:-1], token[-1]
    else:
        number, unit = token, "m"
    if not number.isdigit():
        raise typer.BadParameter(f"看不懂的时长：{token}（示例：10m / 2h / 1d）")
    value = int(number)
    if unit == "s":
        return max(1, value // 60)
    per_unit = units[unit] or 1
    return value * per_unit


def _print_search(rows: list[dict[str, Any]]) -> None:
    """打印跨会话检索结果（时间 + 会话 + 片段）。"""
    if not rows:
        console.print("[dim]没有找到相关的历史会话[/dim]")
        return
    table = Table(title="跨会话检索结果", show_lines=False)
    table.add_column("时间", no_wrap=True)
    table.add_column("会话", overflow="fold", width=14)
    table.add_column("谁", width=5)
    table.add_column("片段", overflow="fold")
    for row in rows:
        table.add_row(
            _format_due(row.get("created_at")),
            (row.get("conversation_title") or "")[:12],
            "用户" if row.get("role") == "user" else "小小",
            row.get("snippet", ""),
        )
    console.print(table)


@app.command()
def search(
    q: str = typer.Argument(..., help="关键词或一句话"),
    limit: int = typer.Option(5, "--limit", "-n", help="返回条数"),
) -> None:
    """在以前的所有会话里检索（不用记得是哪个会话）。"""
    with _client() as client:
        response = client.get("/api/search", params={"q": q, "limit": limit})
        if response.status_code >= 400:
            _fail(response)
        _print_search(response.json())


@app.command()
def remember(
    key: str = typer.Argument(..., help="记忆的键，如 repo_path"),
    value: str = typer.Argument(..., help="记忆的值"),
    scope: str = typer.Option("global", "--scope", help="作用域，默认 global"),
) -> None:
    """写一条长期记忆（同 key 覆盖）。规划时会自动带上这些事实。"""
    with _client() as client:
        response = client.post("/api/memories", json={"key": key, "value": value, "scope": scope})
        if response.status_code >= 400:
            _fail(response)
    console.print(f"[green]已记住[/green] {key} = {value}")


@app.command()
def memories(scope: str = typer.Option("global", "--scope", help="作用域")) -> None:
    """列出长期记忆。"""
    with _client() as client:
        response = client.get("/api/memories", params={"scope": scope})
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()
    if not rows:
        console.print("[dim]还没有任何记忆。用 `xiaoxiao remember 键 值` 加一条。[/dim]")
        return
    table = Table(title=f"长期记忆（{scope}）", show_lines=False)
    table.add_column("键", style="cyan", no_wrap=True)
    table.add_column("值", overflow="fold")
    for row in rows:
        table.add_row(row["key"], row["value"])
    console.print(table)


@app.command()
def forget(
    key: str = typer.Argument(..., help="要忘记的键"),
    scope: str = typer.Option("global", "--scope", help="作用域"),
) -> None:
    """删掉一条长期记忆。"""
    with _client() as client:
        response = client.delete(f"/api/memories/{key}", params={"scope": scope})
        if response.status_code >= 400:
            _fail(response)
    console.print(f"[yellow]已忘记[/yellow] {key}")


@app.command()
def remind(
    text: str = typer.Argument(..., help="提醒内容"),
    in_minutes: str | None = typer.Option(
        None, "--in", "-i", help="多久后提醒，如 10m / 2h / 1d（默认 10m）"
    ),
    at: str | None = typer.Option(None, "--at", help="绝对时间，ISO 8601，如 2026-12-01T09:00"),
) -> None:
    """设一条提醒，到点用系统通知推给你。"""
    payload: dict[str, Any] = {"text": text}
    if at:
        payload["due_at"] = at
    else:
        payload["due_in_minutes"] = _parse_duration(in_minutes or "10m")
    with _client() as client:
        response = client.post("/api/reminders", json=payload)
        if response.status_code >= 400:
            _fail(response)
        data = response.json()
    console.print(f"[green]提醒已设置[/green] {_format_due(data.get('due_at'))}｜{text}")


@app.command()
def reminders(include_done: bool = typer.Option(False, "--all", help="包含已推送/已取消")) -> None:
    """列出提醒。"""
    with _client() as client:
        response = client.get("/api/reminders", params={"include_done": include_done})
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()
    if not rows:
        console.print("[dim]没有待推送的提醒。[/dim]")
        return
    table = Table(title="提醒", show_lines=False)
    table.add_column("ID", style="dim", no_wrap=True)
    table.add_column("时间", no_wrap=True)
    table.add_column("状态", width=8)
    table.add_column("内容", overflow="fold")
    for row in rows:
        table.add_row(row["id"], _format_due(row["due_at"]), row["status"], row["text"])
    console.print(table)


@app.command()
def unremind(reminder_id: str = typer.Argument(..., help="提醒 ID")) -> None:
    """取消一条还没推送的提醒。"""
    with _client() as client:
        response = client.delete(f"/api/reminders/{reminder_id}")
        if response.status_code >= 400:
            _fail(response)
    console.print(f"[yellow]已取消[/yellow] {reminder_id}")


def _lan_ip() -> str | None:
    """猜一个局域网 IP（给手机端用）。

    技巧：UDP connect 不发包，只让内核选一张出口网卡，然后读出来选的地址。
    比解析 ifconfig 稳，也不会因为有多张网卡（Wi-Fi / 有线 / 热点）而猜错。
    """
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.168.0.1", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return None
    finally:
        sock.close()


def _print_phone_entry(port: int) -> None:
    """打印手机端入口 + 一个明确的令牌警告。

    为什么非打印不可：绑 0.0.0.0 等于把 API 暴露给同一个 Wi-Fi 下的所有人，
    而令牌留空时后端是「不校验」的本地开发模式。这两个条件撞一起就是裸奔，
    必须当场说出来，而不是等用户某天发现。
    """
    ip = _lan_ip()
    settings = get_settings()
    if ip:
        console.print(f"[green]手机端可填地址[/green] http://{ip}:{port}  （手机连同一个 Wi-Fi）")
    else:
        console.print(f"[dim]手机端可填地址[/dim] http://<这台 Mac 的局域网 IP>:{port}")
    if not settings.api_token.get_secret_value().strip():
        console.print(
            "[yellow]警告[/yellow] API_TOKEN 为空：现在谁都能调这个接口。"
            "要开放给局域网，先在 .env 里设一个长随机串。"
        )


@app.command()
def serve(
    host: str | None = None,
    port: int | None = None,
    reload: bool = False,
    lan: bool = typer.Option(False, "--lan", help="绑 0.0.0.0，让手机能连（同 Wi-Fi）"),
) -> None:
    """启动云端 API（等价于 uv run uvicorn agent.api.main:app）。"""
    import uvicorn

    settings = get_settings()
    bind_host = "0.0.0.0" if lan else (host or settings.host)
    bind_port = port or settings.port
    if lan:
        _print_phone_entry(bind_port)
    uvicorn.run(
        "agent.api.main:app",
        host=bind_host,
        port=bind_port,
        reload=reload,
    )


@app.command()
def executor() -> None:
    """启动本地执行器（等价于 xiaoxiao-executor）。"""
    from agent.executor.__main__ import main as executor_main

    executor_main()


# ====================================================================
# 一键启动：up
# ====================================================================


def _health(base_url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    """探测云端是否就绪；没起来就返回 None（不抛异常）。"""
    try:
        with httpx.Client(base_url=base_url, timeout=timeout, trust_env=False) as client:
            response = client.get("/health")
            if response.status_code == 200:
                payload = response.json()
                return payload if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 - 探测失败就是「还没起来」
        return None
    return None


def _wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.5) -> bool:
    """轮询等待条件成立。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _spawn(
    args: list[str], log_path: Path, env: dict[str, str] | None = None
) -> subprocess.Popen[bytes]:
    """起一个后台子进程，输出写进日志文件（不干扰会话界面）。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 - 跟着子进程活，退出时统一关
    return subprocess.Popen(  # noqa: S603 - 参数固定，非用户输入
        args,
        stdout=handle,
        stderr=subprocess.STDOUT,
        env=env,
    )


@app.command()
def up(
    no_chat: bool = typer.Option(False, "--no-chat", help="只起服务和执行器，不进会话"),
    lan: bool = typer.Option(False, "--lan", help="绑 0.0.0.0，让手机能连（同 Wi-Fi）"),
) -> None:
    """一键启动：云端 + 执行器 + 进入会话。Ctrl+C 全部退出。"""
    settings = get_settings()
    base_url = settings.api_base_url
    # 绑 0.0.0.0 只影响「谁来连我」；执行器仍然连 127.0.0.1，不走外网回环
    bind_host = "0.0.0.0" if lan else settings.host
    children: list[subprocess.Popen[bytes]] = []

    try:
        # ---- 1. 云端 ----
        health = _health(base_url)
        if health is not None:
            console.print(f"[dim]已有服务在跑（{base_url}），直接复用[/dim]")
            if lan:
                _print_phone_entry(settings.port)
        else:
            server_log = settings.data_dir / "up-server.log"
            children.append(
                _spawn(
                    [
                        sys.executable, "-m", "uvicorn", "agent.api.main:app",
                        "--host", bind_host, "--port", str(settings.port),
                    ],
                    server_log,
                )
            )
            if not _wait_until(lambda: _health(base_url) is not None, timeout=30):
                console.print(f"[red]云端启动失败[/red]，日志：{server_log}")
                raise typer.Exit(code=1)
            console.print(f"[green]云端已就绪[/green] {base_url}")
            if lan:
                _print_phone_entry(settings.port)

        # ---- 2. 本地执行器 ----
        executor_log = settings.data_dir / "up-executor.log"
        env = {**os.environ, "EXECUTOR_URL": f"ws://{settings.host}:{settings.port}/ws/executor"}
        children.append(_spawn([sys.executable, "-m", "agent.executor"], executor_log, env))

        def device_online() -> bool:
            info = _health(base_url)
            return bool(info and info.get("devices_online", 0) >= 1)

        if not _wait_until(device_online, timeout=25):
            console.print(
                f"[yellow]执行器 25 秒内没连上[/yellow]，日志：{executor_log}\n"
                "（闲聊仍可用；要动手请看日志排查）"
            )
        else:
            console.print("[green]执行器已上线[/green]（6 项能力）")

        # ---- 3. 进会话（或纯后台常驻）----
        if no_chat:
            console.print("[dim]已进入常驻模式，Ctrl+C 退出[/dim]")
            while True:
                time.sleep(1)

        chat(conv=None, last=False, title="终端会话")

    except KeyboardInterrupt:
        console.print("\n[dim]正在关闭…[/dim]")
    finally:
        # 只关自己起的子进程；复用别人的服务时 children 为空，不会误杀
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        if children:
            console.print("[dim]服务与执行器已停止[/dim]")


@app.callback(invoke_without_command=True)
def _default_entry(ctx: typer.Context) -> None:
    """直接敲 `xiaoxiao` 就等于 `xiaoxiao up`（一条命令跑起来）。"""
    if ctx.invoked_subcommand is None:
        # 必须显式传参数：Typer 命令函数被「直接调用」时，形参默认值是 OptionInfo 对象
        # （不是 False），而 OptionInfo 是真值 → 会误判成 --no-chat / --lan。踩过一次。
        up(no_chat=False, lan=False)


if __name__ == "__main__":
    app()
