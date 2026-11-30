"""子任务规划器单元测试：合法 DAG、环、未知能力、两次非法后退化。

全部用脚本化假模型，不打真实 API。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from agent.config.settings import get_settings
from agent.workflow import planner

pytestmark = pytest.mark.anyio


class ScriptedLLM:
    """按顺序返回预设输出；调用次数超过脚本长度直接失败（防止悄悄多试）。"""

    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.batches: list[list[str]] = []

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        self.batches.append([str(getattr(m, "content", "")) for m in messages])
        if not self.outputs:
            raise AssertionError("规划器调用了比预期更多的模型次数")
        return AIMessage(content=self.outputs.pop(0))


def _use_llm(monkeypatch: pytest.MonkeyPatch, outputs: list[str]) -> ScriptedLLM:
    llm = ScriptedLLM(outputs)
    monkeypatch.setattr(planner, "build_llm", lambda *a, **k: llm)
    return llm


def _payload(subtasks: list[dict[str, Any]]) -> str:
    return json.dumps({"subtasks": subtasks}, ensure_ascii=False)


async def test_plan_valid_dag(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法 DAG：id/依赖/审批标记原样保留。"""
    llm = _use_llm(
        monkeypatch,
        [
            _payload(
                [
                    {
                        "id": "s1",
                        "title": "分析",
                        "description": "阅读代码并给出结论",
                        "capability": "code_analysis",
                        "depends_on": [],
                        "requires_approval": False,
                    },
                    {
                        "id": "s2",
                        "title": "修改",
                        "description": "根据结论修改代码",
                        "capability": "code_edit",
                        "depends_on": ["s1"],
                        "requires_approval": True,
                    },
                ]
            )
        ],
    )

    work = await planner.plan_subtasks(
        "改一下代码",
        memories="（暂无）",
        agent_capabilities={"code_analysis", "code_edit"},
    )
    plans = work.subtasks

    assert work.working_directory is None
    assert [plan.id for plan in plans] == ["s1", "s2"]
    assert plans[1].depends_on == ["s1"]
    assert plans[1].requires_approval is True
    assert len(llm.batches) == 1


async def test_plan_cycle_retries_then_accepts_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有环 → 带着错误重试；第二次给出合法 DAG 后采用。"""
    cycle = _payload(
        [
            {
                "id": "s1",
                "title": "A",
                "description": "A",
                "capability": "code_analysis",
                "depends_on": ["s2"],
            },
            {
                "id": "s2",
                "title": "B",
                "description": "B",
                "capability": "code_edit",
                "depends_on": ["s1"],
            },
        ]
    )
    valid = _payload(
        [
            {
                "id": "s1",
                "title": "A",
                "description": "A",
                "capability": "code_analysis",
                "depends_on": [],
            }
        ]
    )
    llm = _use_llm(monkeypatch, [cycle, valid])

    work = await planner.plan_subtasks(
        "目标", agent_capabilities={"code_analysis", "code_edit"}
    )
    plans = work.subtasks

    assert [plan.id for plan in plans] == ["s1"]
    assert len(llm.batches) == 2
    # 第二次调用必须把错误原因回喂给模型
    assert "环" in llm.batches[1][-1]


async def test_plan_drops_unknown_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """能力不在可用集合里的子任务被丢弃（依赖它的下游也一并丢弃）。"""
    _use_llm(
        monkeypatch,
        [
            _payload(
                [
                    {
                        "id": "s1",
                        "title": "分析",
                        "description": "可以做的",
                        "capability": "code_analysis",
                        "depends_on": [],
                    },
                    {
                        "id": "s2",
                        "title": "魔法",
                        "description": "能力不存在",
                        "capability": "magic_capability",
                        "depends_on": [],
                    },
                    {
                        "id": "s3",
                        "title": "依赖魔法",
                        "description": "上游被丢弃",
                        "capability": "code_analysis",
                        "depends_on": ["s2"],
                    },
                ]
            )
        ],
    )

    work = await planner.plan_subtasks(
        "目标", agent_capabilities={"code_analysis"}
    )
    plans = work.subtasks

    assert [plan.id for plan in plans] == ["s1"]


async def test_plan_two_invalid_outputs_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两次都非法 → 退化为单个 code_analysis 子任务。"""
    llm = _use_llm(monkeypatch, ["这不是 JSON", _payload([])])

    work = await planner.plan_subtasks(
        "用户目标", agent_capabilities={"code_analysis", "code_edit"}
    )
    plans = work.subtasks

    assert work.working_directory is None
    assert len(plans) == 1
    assert plans[0].id == "s1"
    assert plans[0].capability == "code_analysis"
    assert plans[0].description == "用户目标"
    assert len(llm.batches) == 2


async def test_plan_fallback_uses_first_available_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """code_analysis 不存在时，兜底能力取可用集合里排序最靠前的一个。"""
    _use_llm(monkeypatch, ["{}", "{}"])

    plans = await planner.plan_subtasks(
        "目标", agent_capabilities={"research", "general_task"}
    )

    assert plans.subtasks[0].capability == "general_task"


def _plan_with_directory(working_directory: str) -> str:
    """构造带顶层 working_directory 的合法规划 JSON。"""
    return json.dumps(
        {
            "working_directory": working_directory,
            "subtasks": [
                {
                    "id": "s1",
                    "title": "审查代码",
                    "description": "阅读并审查目标文件",
                    "capability": "code_analysis",
                    "depends_on": [],
                }
            ],
        },
        ensure_ascii=False,
    )


async def test_plan_keeps_safe_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """工作目录在 allowed_roots 内且存在：原样（解析成绝对路径）保留。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()
    _use_llm(monkeypatch, [_plan_with_directory(str(workdir))])

    work = await planner.plan_subtasks(
        "审查 repo 里的代码", agent_capabilities={"code_analysis"}
    )

    assert work.working_directory == str(workdir.resolve())
    assert [plan.id for plan in work.subtasks] == ["s1"]


async def test_plan_degrades_unsafe_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """路径越界/不存在：降级为 None，规划本身照常成功。"""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("ALLOWED_ROOTS", str(allowed))
    get_settings.cache_clear()

    _use_llm(monkeypatch, [_plan_with_directory(str(tmp_path / "missing"))])
    work = await planner.plan_subtasks(
        "审查代码", agent_capabilities={"code_analysis"}
    )
    assert work.working_directory is None
    assert [plan.id for plan in work.subtasks] == ["s1"]

    # 另一个越界路径（存在但不在 allowed_roots 内）同样降级
    _use_llm(monkeypatch, [_plan_with_directory("/etc")])
    work = await planner.plan_subtasks(
        "审查代码", agent_capabilities={"code_analysis"}
    )
    assert work.working_directory is None


# ------------------------------------------------------------ 工作目录推断


def test_infer_file_path_uses_parent(tmp_path: Path) -> None:
    """提到文件路径 → 推断出文件所在目录。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    target = workdir / "demo.py"
    target.write_text("print('hi')", encoding="utf-8")

    assert planner._infer_working_directory([f"读取 {target}"]) == str(workdir.resolve())


def test_infer_directory_path_uses_itself(tmp_path: Path) -> None:
    """提到目录路径 → 直接用目录本身。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()

    assert planner._infer_working_directory(
        [f"审查 {workdir} 下的代码"]
    ) == str(workdir.resolve())


def test_infer_missing_path_returns_none(tmp_path: Path) -> None:
    """路径不存在 → 不猜测，返回 None。"""
    missing = tmp_path / "no_such_dir" / "demo.py"

    assert planner._infer_working_directory([f"读取 {missing}"]) is None


def test_infer_expands_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """~/x 会展开成当前 HOME 下的绝对路径。"""
    home = tmp_path / "home"
    project = home / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    assert planner._infer_working_directory(["看看 ~/proj"]) == str(project.resolve())


def _payload_with_description(
    description: str, working_directory: str | None = None
) -> str:
    """构造只有一个子任务的规划 JSON，description 可控。"""
    data: dict[str, Any] = {
        "subtasks": [
            {
                "id": "s1",
                "title": "审查代码",
                "description": description,
                "capability": "code_analysis",
                "depends_on": [],
            }
        ]
    }
    if working_directory is not None:
        data["working_directory"] = working_directory
    return json.dumps(data, ensure_ascii=False)


async def test_plan_infers_working_directory_from_description(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """模型没给 working_directory，但描述里带了存在的文件：推断出父目录。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    target = workdir / "demo.py"
    target.write_text("print('hi')", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    _use_llm(monkeypatch, [_payload_with_description(f"读取 {target} 并审查")])
    work = await planner.plan_subtasks(
        "帮我审查代码", agent_capabilities={"code_analysis"}
    )

    assert work.working_directory == str(workdir.resolve())


async def test_plan_invalid_model_directory_falls_back_to_inference(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """模型给的路径非法时，不直接放弃，改用描述里推断出的合法路径。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    target = workdir / "demo.py"
    target.write_text("print('hi')", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    _use_llm(
        monkeypatch,
        [_payload_with_description(f"读取 {target} 并审查", working_directory="/etc")],
    )
    work = await planner.plan_subtasks(
        "帮我审查代码", agent_capabilities={"code_analysis"}
    )

    assert work.working_directory == str(workdir.resolve())


async def test_plan_model_directory_beats_inference(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """模型给了合法工作目录时优先用模型的，即使描述里还有别的路径。"""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    described = tmp_path / "described"
    described.mkdir()
    target = described / "demo.py"
    target.write_text("print('hi')", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    _use_llm(
        monkeypatch,
        [_payload_with_description(f"读取 {target} 并审查", working_directory=str(chosen))],
    )
    work = await planner.plan_subtasks(
        "帮我审查代码", agent_capabilities={"code_analysis"}
    )

    assert work.working_directory == str(chosen.resolve())
