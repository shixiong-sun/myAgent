"""调度台（DISPATCH）单元测试：登记幂等、抢卡原子性、交卡权限。

用临时 SQLite **文件库**（不是内存库）：抢卡靠的是 `UPDATE ... WHERE` 的原子性，
内存库在单连接下会把并发语义测掉，测出来的「绿」不可信。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from typer.testing import CliRunner

import agent.cli.main as cli
from agent.db.models import Base, Subtask, Task
from agent.services.dispatch_board import (
    CARD_INTENT,
    CardNotClaimable,
    CardSpec,
    DispatchBoard,
    ReportInvalid,
    render_report,
)

pytestmark = pytest.mark.anyio


async def _make_factory(
    tmp_path: Path, name: str
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _spec(card_id: str = "R1-T3", **kwargs: Any) -> CardSpec:
    base: dict[str, Any] = {
        "round_name": "R1",
        "card_id": card_id,
        "title": "调度协议固化",
        "why": "调度流程只活在聊天记录里",
        "acceptance": ["CLI 四个子命令可用", "抢卡幂等"],
        "timebox_min": 60,
        "branch": "r1-t3-dispatch",
        "role": "学习 / 优化",
        "handle": "@xiaoxiao",
    }
    base.update(kwargs)
    return CardSpec(**base)


async def test_create_card_is_idempotent(
    tmp_path: Path,
) -> None:
    """同一轮同一张卡登记两次，只留一行 tasks + 一行 subtasks。"""
    engine, factory = await _make_factory(tmp_path, "create.db")
    try:
        async with factory() as session:
            first, created_first = await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            second, created_second = await DispatchBoard(session).create_card(_spec())

        assert created_first is True
        assert created_second is False
        assert first["task_id"] == second["task_id"]
        assert first["card_id"] == "R1-T3"
        assert first["branch"] == "r1-t3-dispatch"
        assert first["timebox_min"] == 60
        assert first["status"] == "open"
        assert first["owner"] is None

        async with factory() as session:
            tasks = await session.scalar(
                select(func.count()).select_from(Task).where(Task.intent == CARD_INTENT)
            )
            subtasks = await session.scalar(select(func.count()).select_from(Subtask))
        assert tasks == 1
        assert subtasks == 1
    finally:
        await engine.dispose()


async def test_claim_is_atomic_only_one_wins(tmp_path: Path) -> None:
    """两个 Agent 同时抢同一张卡，只有一个成功。"""
    engine, factory = await _make_factory(tmp_path, "claim.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())

        async def _claim(agent: str) -> bool:
            async with factory() as session:
                won, _ = await DispatchBoard(session).claim("R1-T3", agent)
                return won

        results = await asyncio.gather(_claim("claude"), _claim("codex"))
        assert sorted(results) == [False, True]

        async with factory() as session:
            view = await DispatchBoard(session).get_card("R1-T3")
        assert view is not None
        assert view["status"] == "claimed"
        assert view["owner"] in {"claude", "codex"}
    finally:
        await engine.dispose()


async def test_claim_twice_same_agent_second_loses(tmp_path: Path) -> None:
    """同一个人抢两次也只有第一次算数（幂等，不刷新 started_at）。"""
    engine, factory = await _make_factory(tmp_path, "claim2.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            won_first, view_first = await DispatchBoard(session).claim("R1-T3", "claude")
        async with factory() as session:
            won_second, view_second = await DispatchBoard(session).claim("R1-T3", "claude")

        assert won_first is True
        assert won_second is False
        assert view_first["started_at"] == view_second["started_at"]
    finally:
        await engine.dispose()


async def test_report_requires_claim_and_owner(tmp_path: Path) -> None:
    """没抢就不能交；抢了以后别人也不能替你交。"""
    engine, factory = await _make_factory(tmp_path, "report_guard.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())

        async with factory() as session:
            with pytest.raises(CardNotClaimable):
                await DispatchBoard(session).report(
                    "R1-T3",
                    agent_id="claude",
                    branch="r1-t3-dispatch",
                    files=["a.py"],
                    gates=["341 passed"],
                    problems=[],
                )

        async with factory() as session:
            await DispatchBoard(session).claim("R1-T3", "claude")

        async with factory() as session:
            with pytest.raises(CardNotClaimable):
                await DispatchBoard(session).report(
                    "R1-T3",
                    agent_id="codex",
                    branch="r1-t3-dispatch",
                    files=["a.py"],
                    gates=["341 passed"],
                    problems=[],
                )
    finally:
        await engine.dispose()


async def test_report_closes_card_and_stores_four_items(tmp_path: Path) -> None:
    """交卡后状态变 done，四项原样落到 subtask.result 与 tasks.report。"""
    engine, factory = await _make_factory(tmp_path, "report_ok.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            await DispatchBoard(session).claim("R1-T3", "claude")
        async with factory() as session:
            view = await DispatchBoard(session).report(
                "R1-T3",
                agent_id="claude",
                branch="r1-t3-dispatch",
                files=["src/agent/services/dispatch_board.py"],
                gates=["341 passed, 3 skipped", "All checks passed!", "Success: no issues"],
                problems=["真 CLI 未覆盖"],
            )

        assert view["status"] == "done"
        assert view["report"]["branch"] == "r1-t3-dispatch"
        assert view["report"]["files"] == ["src/agent/services/dispatch_board.py"]
        assert len(view["report"]["gates"]) == 3
        assert view["report"]["problems"] == ["真 CLI 未覆盖"]

        async with factory() as session:
            task = await session.get(Task, view["task_id"])
            subtask = await session.get(Subtask, view["subtask_id"])
        assert task is not None and subtask is not None
        assert subtask.status == "completed"
        assert "r1-t3-dispatch" in task.report
        assert "真 CLI 未覆盖" in task.report

        # 交过之后不能再交第二次
        async with factory() as session:
            with pytest.raises(CardNotClaimable):
                await DispatchBoard(session).report(
                    "R1-T3",
                    agent_id="claude",
                    branch="r1-t3-dispatch",
                    files=["a.py"],
                    gates=["x"],
                    problems=[],
                )
    finally:
        await engine.dispose()


async def test_resolve_is_case_insensitive_and_round_filter_works(tmp_path: Path) -> None:
    """卡号大小写不敏感；按轮次过滤不会串轮。"""
    engine, factory = await _make_factory(tmp_path, "resolve.db")
    try:
        async with factory() as session:
            board = DispatchBoard(session)
            await board.create_card(_spec("R1-T1", branch="r1-t1-realchain"))
            await board.create_card(_spec("R1-T2", branch="r1-t2-single-writer"))
            await board.create_card(
                _spec("R2-T1", round_name="R2", branch="r2-t1-anything")
            )

        async with factory() as session:
            board = DispatchBoard(session)
            assert (await board.get_card("r1-t1") or {}).get("branch") == "r1-t1-realchain"
            assert (await board.get_card("R2-t1") or {}).get("branch") == "r2-t1-anything"
            r1 = await board.list_cards("r1")
            assert [card["card_id"] for card in r1] == ["R1-T1", "R1-T2"]
            assert len(await board.list_cards()) == 3
    finally:
        await engine.dispose()


async def test_release_returns_card_to_open_with_audit(tmp_path: Path) -> None:
    """释放后卡回到待认领，旧认领行留作审计（cancelled + 原因）。"""
    engine, factory = await _make_factory(tmp_path, "release.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            await DispatchBoard(session).claim("R1-T3", "claude")
        async with factory() as session:
            view = await DispatchBoard(session).release(
                "R1-T3", agent_id="claude", reason="领取人进程挂了"
            )

        assert view["status"] == "open"
        assert view["owner"] is None
        assert view["attempts"] == 2

        async with factory() as session:
            rows = (
                await session.scalars(
                    select(Subtask).where(Subtask.task_id == view["task_id"]).order_by(Subtask.seq)
                )
            ).all()
        assert [row.status for row in rows] == ["cancelled", "ready"]
        assert rows[0].assigned_agent_id == "claude"
        assert rows[0].error == "领取人进程挂了"
    finally:
        await engine.dispose()


async def test_release_requires_holder_unless_forced(tmp_path: Path) -> None:
    """别人不能释放；调度 --force 才能拿走，且必须写原因。"""
    engine, factory = await _make_factory(tmp_path, "release_guard.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            await DispatchBoard(session).claim("R1-T3", "claude")

        async with factory() as session:
            with pytest.raises(CardNotClaimable):
                await DispatchBoard(session).release(
                    "R1-T3", agent_id="codex", reason="想抢"
                )

        async with factory() as session:
            view = await DispatchBoard(session).release(
                "R1-T3", agent_id="hermes", force=True, reason="claude 进程已死"
            )
        assert view["status"] == "open"

        # 已经回到待认领，再释放一次要报错，而不是反复造行
        async with factory() as session:
            with pytest.raises(CardNotClaimable):
                await DispatchBoard(session).release(
                    "R1-T3", agent_id="hermes", force=True, reason="重复释放"
                )
    finally:
        await engine.dispose()


async def test_released_card_can_be_reclaimed_and_reported(tmp_path: Path) -> None:
    """释放 → 别人抢 → 交卡，全链路走得通（R2 的换人场景）。"""
    engine, factory = await _make_factory(tmp_path, "release_reclaim.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            await DispatchBoard(session).claim("R1-T3", "claude")
        async with factory() as session:
            await DispatchBoard(session).release(
                "R1-T3", agent_id="claude", reason="要换人"
            )
        async with factory() as session:
            won, _ = await DispatchBoard(session).claim("R1-T3", "codex")
        assert won is True
        async with factory() as session:
            view = await DispatchBoard(session).report(
                "R1-T3",
                agent_id="codex",
                branch="r1-t3-dispatch",
                files=["a.py"],
                gates=["351 passed, 3 skipped", "All checks passed!", "Success: no issues"],
                problems=["无"],
            )
        assert view["status"] == "done"
        assert view["owner"] == "codex"
    finally:
        await engine.dispose()


def test_render_report_handles_empty_problems() -> None:
    """没有未解问题时报告里写「无」，不出现空 section。"""
    text = render_report(
        {"branch": "r1-t3-dispatch", "files": ["a.py"], "gates": ["ok"], "problems": []}
    )
    assert "**分支**：`r1-t3-dispatch`" in text
    assert "未解问题" in text
    assert "无" in text


# ------------------------------------------------------------------ CLI 侧
runner = CliRunner()


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    transport = httpx.MockTransport(handler)

    def _client() -> httpx.Client:
        return httpx.Client(transport=transport, base_url="http://test", timeout=5.0)

    monkeypatch.setattr(cli, "_client", _client)


CARD_ROW: dict[str, Any] = {
    "card_id": "R1-T3",
    "title": "调度协议固化",
    "status": "open",
    "owner": None,
    "handle": "@xiaoxiao",
    "branch": "r1-t3-dispatch",
    "timebox_min": 60,
    "task_id": "card_demo",
}


def test_cli_dispatch_list_renders_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    """`xiaoxiao dispatch list` 只依赖 /api/dispatch/cards。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=[CARD_ROW])

    _patch_client(monkeypatch, handler)
    result = runner.invoke(cli.app, ["dispatch", "list"], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    assert "R1-T3" in result.output
    assert "待认领" in result.output
    assert "r1-t3-dispatch" in result.output
    assert seen and "/api/dispatch/cards" in seen[0]


def test_cli_dispatch_new_posts_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """`dispatch new` 把五个卡字段一起发出去，并在输出里给下一步命令。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured["url"] = str(request.url)
        captured["body"] = _json.loads(request.content)
        return httpx.Response(201, json={**CARD_ROW, "created": True})

    _patch_client(monkeypatch, handler)
    result = runner.invoke(
        cli.app,
        [
            "dispatch",
            "new",
            "--card",
            "R1-T3",
            "--title",
            "调度协议固化",
            "--why",
            "流程只在聊天记录里",
            "--accept",
            "CLI 可用",
            "--timebox",
            "60",
            "--branch",
            "r1-t3-dispatch",
        ],
        env={"COLUMNS": "200"},
    )

    assert result.exit_code == 0, result.output
    assert captured["body"]["card_id"] == "R1-T3"
    assert captured["body"]["acceptance"] == ["CLI 可用"]
    assert captured["body"]["timebox_min"] == 60
    assert captured["body"]["branch"] == "r1-t3-dispatch"
    assert "dispatch claim R1-T3" in result.output


def test_cli_dispatch_release_posts_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """`dispatch release` 必须带原因，并把 force 原样透传。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured["url"] = str(request.url)
        captured["body"] = _json.loads(request.content)
        return httpx.Response(200, json={**CARD_ROW, "status": "open", "attempts": 2})

    _patch_client(monkeypatch, handler)
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    result = runner.invoke(
        cli.app,
        [
            "dispatch",
            "release",
            "R1-T3",
            "--agent",
            "hermes",
            "--reason",
            "claude 进程挂了",
            "--force",
        ],
        env={"COLUMNS": "200", "DISPATCH_ADMIN_TOKEN": "test-admin-token-0123456789abcdef"},
    )
    get_settings.cache_clear()

    assert result.exit_code == 0, result.output
    assert captured["url"].endswith("/api/dispatch/cards/R1-T3/release")
    assert captured["body"] == {"agent": "hermes", "reason": "claude 进程挂了", "force": True}
    assert "待认领" in result.output


def test_cli_dispatch_report_requires_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺 --gate 时 CLI 直接拦下，不发请求（门禁是硬要求）。"""
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不该被调到
        called.append(str(request.url))
        return httpx.Response(200, json={})

    _patch_client(monkeypatch, handler)
    result = runner.invoke(
        cli.app,
        ["dispatch", "report", "R1-T3", "--agent", "claude", "--branch", "b", "--file", "a.py"],
        env={"COLUMNS": "200"},
    )

    assert result.exit_code == 1
    assert "门禁" in result.output
    assert called == []


async def test_report_rejects_incomplete_four_items(tmp_path: Path) -> None:
    """交卡四项不合格要当场拒绝，且卡状态不能被动过（不能「先完卡再报错」）。"""
    engine, factory = await _make_factory(tmp_path, "report_strict.db")
    try:
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())
        async with factory() as session:
            await DispatchBoard(session).claim("R1-T3", "claude")

        good: dict[str, Any] = {
            "agent_id": "claude",
            "branch": "r1-t3-dispatch",
            "files": ["src/agent/services/dispatch_board.py"],
            "gates": ["341 passed, 3 skipped", "All checks passed!", "Success: no issues"],
            "problems": ["无"],
        }
        cases: dict[str, dict[str, Any]] = {
            "空分支": {**good, "branch": "   "},
            "没有改动文件": {**good, "files": []},
            "门禁只有两行": {**good, "gates": ["341 passed", "All checks passed!"]},
            "门禁里有空白行": {**good, "gates": ["341 passed", "   ", "Success"]},
            "门禁某项超长": {**good, "gates": ["x" * 501, "All checks passed!", "Success"]},
            "未解问题字段空着": {**good, "problems": []},
        }
        for name, kwargs in cases.items():
            async with factory() as session:
                with pytest.raises(ReportInvalid):
                    await DispatchBoard(session).report("R1-T3", **kwargs)
            async with factory() as session:
                view = await DispatchBoard(session).get_card("R1-T3")
            assert view is not None
            assert view["status"] != "done", f"{name} 被拒后卡却变成了 done"

        async with factory() as session:
            view = await DispatchBoard(session).report("R1-T3", **good)
        assert view["status"] == "done"
        assert len(view["report"]["gates"]) == 3
        assert view["report"]["problems"] == ["无"]

        # 空白字符会被规整掉，不会原样入库
        async with factory() as session:
            await DispatchBoard(session).create_card(_spec("R2-T9"))
        async with factory() as session:
            await DispatchBoard(session).claim("R2-T9", "claude")
        async with factory() as session:
            view2 = await DispatchBoard(session).report(
                "R2-T9",
                agent_id="claude",
                branch="  r2-t9-branch  ",
                files=["  a.py  "],
                gates=["  g1  ", "  g2  ", "  g3  "],
                problems=["无"],
            )
        assert view2["report"]["branch"] == "r2-t9-branch"
        assert view2["report"]["files"] == ["a.py"]
        assert view2["report"]["gates"] == ["g1", "g2", "g3"]
    finally:
        await engine.dispose()
