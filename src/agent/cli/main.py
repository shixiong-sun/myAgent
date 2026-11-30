"""JARVIS 终端客户端（Typer + Rich）。

用法：
    uv run jarvis ask "检查一下我的 Mac 系统状态"
    uv run jarvis approve task_xxx
    uv run jarvis show task_xxx
    uv run jarvis tasks
    uv run jarvis devices
    uv run jarvis serve        # 顺手把云端 API 跑起来
    uv run jarvis executor     # 顺手把本地执行器跑起来

设计取舍：CLI 只做 HTTP 客户端，所有判断都在云端。
这样手机 App 接进来时，用的是同一套接口，不用在客户端里复制业务逻辑。
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table

from agent.config.settings import get_settings

app = typer.Typer(add_completion=False, help="JARVIS 命令行客户端")
console = Console()


def _client() -> httpx.Client:
    """构造带令牌的 HTTP 客户端。"""
    settings = get_settings()
    headers: dict[str, str] = {}
    token = settings.api_token.get_secret_value()
    if token:
        headers["X-API-Token"] = token
    return httpx.Client(base_url=settings.api_base_url, headers=headers, timeout=120.0)


def _fail(response: httpx.Response) -> None:
    """统一处理错误响应：打印后退出。"""
    try:
        detail = response.json().get("detail", response.text)
    except Exception:  # noqa: BLE001
        detail = response.text
    console.print(f"[red]请求失败 {response.status_code}[/red]：{detail}")
    raise typer.Exit(code=1)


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
        console.print(Panel(Markdown(task["report"]), title="JARVIS 汇报", border_style="green"))
    if task.get("error"):
        console.print(Panel(task["error"], title="错误", border_style="red"))


@app.command()
def ask(
    message: str = typer.Argument(..., help="你要 JARVIS 做的事，或想聊的话"),
    conversation_id: str | None = typer.Option(None, "--conv", help="续接已有会话"),
) -> None:
    """发一句话给 JARVIS。闲聊会直接回答；需要动手时会先出方案等你批准。"""
    with _client() as client:
        response = client.post(
            "/api/chat", json={"message": message, "conversation_id": conversation_id}
        )
        if response.status_code >= 400:
            _fail(response)
        data = response.json()

    # 模型的回复常带 markdown（列表、加粗），用 Markdown 渲染而不是原样打印
    console.print(Panel(Markdown(data.get("reply", "")), title="JARVIS", border_style="blue"))
    if data.get("plan"):
        _print_plan(data["plan"])
        console.print(
            f"\n[bold yellow]需要你批准[/bold yellow]："
            f"jarvis approve {data['task_id']}    （拒绝：jarvis reject {data['task_id']}）"
        )


@app.command()
def tasks(limit: int = typer.Option(10, "--limit", "-n", help="返回条数")) -> None:
    """列出最近的任务。"""
    with _client() as client:
        response = client.get("/api/tasks/recent", params={"limit": limit})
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
        response = client.post(f"/api/tasks/{task_id}/approve", json={"comment": note})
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
    """盯着一个任务直到结束。"""
    _watch(task_id)


def _watch(task_id: str, interval: float = 1.5, timeout: int = 300) -> None:
    """轮询任务状态，直到终态或超时。"""
    terminal = {"succeeded", "partial", "failed", "rejected", "cancelled"}
    deadline = time.time() + timeout
    last_status = ""
    with _client() as client:
        while time.time() < deadline:
            response = client.get(f"/api/tasks/{task_id}")
            if response.status_code >= 400:
                _fail(response)
            data = response.json()
            status = data.get("status", "")
            if status != last_status:
                console.print(f"[dim]状态：{status}[/dim]")
                last_status = status
            if status in terminal:
                _print_task(data)
                return
            time.sleep(interval)
    console.print("[yellow]等待超时，任务可能还在执行，用 jarvis show 查看[/yellow]")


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
def devices() -> None:
    """查看在线执行器与能力。"""
    with _client() as client:
        response = client.get("/api/devices")
        if response.status_code >= 400:
            _fail(response)
        rows = response.json()

    if not rows:
        console.print("[dim]还没有执行器注册过，先跑 uv run jarvis-executor[/dim]")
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


@app.command()
def serve(host: str | None = None, port: int | None = None, reload: bool = False) -> None:
    """启动云端 API（等价于 uv run uvicorn agent.api.main:app）。"""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "agent.api.main:app",
        host=host or settings.host,
        port=port or settings.port,
        reload=reload,
    )


@app.command()
def executor() -> None:
    """启动本地执行器（等价于 uv run jarvis-executor）。"""
    from agent.executor.__main__ import main as executor_main

    executor_main()


if __name__ == "__main__":
    app()
