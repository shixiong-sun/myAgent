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
    """合法 DAG：保留 id/依赖，忽略模型擅自添加的子任务审批要求。"""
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
    assert plans[1].requires_approval is False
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
    """形状非法的模型路径：降级为 None，规划本身照常成功。

    注意：ALLOWED_ROOTS 的越界判断已经从云端移走（云端看不到执行机的文件系统），
    所以「存在但不在 allowed_roots 里」不再在规划阶段被拒，而是交给执行端。
    这里覆盖的仍然是云端确实能拒的那一类：.. 逃逸等形状非法路径。
    """
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("ALLOWED_ROOTS", str(allowed))
    get_settings.cache_clear()

    _use_llm(monkeypatch, [_plan_with_directory("../../etc/passwd")])
    work = await planner.plan_subtasks(
        "审查代码", agent_capabilities={"code_analysis"}
    )
    assert work.working_directory is None
    assert [plan.id for plan in work.subtasks] == ["s1"]

    # 控制字符同样不可接受
    _use_llm(monkeypatch, [_plan_with_directory("/tmp/bad\x00dir")])
    work = await planner.plan_subtasks(
        "审查代码", agent_capabilities={"code_analysis"}
    )
    assert work.working_directory is None


async def test_plan_keeps_absolute_path_unknown_to_cloud(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """本机不存在的绝对路径：保留（交给执行端校验），不静默降级。

    这是「云端调度 Mac」的关键：用户写 /Users/x/Projects/FishMind，
    云端根本没有这个目录，但必须原样下发。
    """
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    target = "/Users/someone/Projects/FishMind"
    _use_llm(monkeypatch, [_plan_with_directory(target)])
    work = await planner.plan_subtasks(
        "审查代码", agent_capabilities={"code_analysis"}
    )
    assert work.working_directory == target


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


def test_infer_missing_absolute_path_kept_for_executor(tmp_path: Path) -> None:
    """本机不存在的绝对路径：保留给执行端校验，不再直接丢弃。

    云端看不到 Mac 的文件系统，丢掉用户明确写的路径会让 Agent 在默认家目录里跑，
    用户却以为它在读目标项目。存在性校验交给执行端（CliAdapter / Host）。
    """
    missing = tmp_path / "no_such_dir" / "demo.py"

    assert planner._infer_working_directory([f"读取 {missing}"]) == str(missing)


def test_infer_rejects_shape_invalid_path() -> None:
    """形状非法（.. 逃逸）的路径一律不猜。"""
    assert planner._infer_working_directory(["读取 /tmp/../../etc/passwd"]) is None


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
    """模型给的路径形状非法时，不直接放弃，改用描述里推断出的合法路径。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    target = workdir / "demo.py"
    target.write_text("print('hi')", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    _use_llm(
        monkeypatch,
        [
            _payload_with_description(
                f"读取 {target} 并审查", working_directory="../../etc"
            )
        ],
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


def test_generic_capability_is_narrowed_for_system_queries() -> None:
    """「查磁盘」被模型写成 general_task 时，代码侧归一到 disk_usage。

    真机教训：同一句话两次规划，一次给 disk_usage（秒级）、一次给 general_task
    （派给通用 CLI，7 分 47 秒）。这种强信号查询不能交给模型随机决定。
    """
    from agent.workflow.planner import _validate_plans

    available = {"disk_usage", "system_info", "general_task", "code_analysis"}
    plans = _validate_plans(
        {
            "subtasks": [
                {
                    "id": "s1",
                    "title": "查看磁盘剩余空间",
                    "description": "看看本机磁盘还剩多少可用空间",
                    "capability": "general_task",
                    "depends_on": [],
                    "requires_approval": False,
                }
            ]
        },
        available,
        8,
    )

    assert plans[0].capability == "disk_usage"


def test_code_tasks_are_not_narrowed() -> None:
    """带「代码/测试」等字样的任务不能被关键词误伤成系统查询。"""
    from agent.workflow.planner import _validate_plans

    available = {"system_info", "general_task"}
    plans = _validate_plans(
        {
            "subtasks": [
                {
                    "id": "s1",
                    "title": "优化内存占用过高的代码",
                    "description": "重构缓存模块，修复内存泄漏",
                    "capability": "general_task",
                    "depends_on": [],
                    "requires_approval": False,
                }
            ]
        },
        available,
        8,
    )

    assert plans[0].capability == "general_task"


def test_narrowing_skipped_when_capability_unavailable() -> None:
    """窄能力不可用时保持 general_task：宁慢勿错（派不出去更糟）。"""
    from agent.workflow.planner import _validate_plans

    available = {"general_task"}
    plans = _validate_plans(
        {
            "subtasks": [
                {
                    "id": "s1",
                    "title": "查看磁盘剩余空间",
                    "description": "看磁盘",
                    "capability": "general_task",
                    "depends_on": [],
                    "requires_approval": False,
                }
            ]
        },
        available,
        8,
    )

    assert plans[0].capability == "general_task"


# --------------------------------------------------- B1：窄能力误判反向降级


def _validate_one(capability: str, title: str, description: str, available: set[str]):
    """构造单子任务规划并跑完整校验。"""
    from agent.workflow.planner import _validate_plans

    return _validate_plans(
        {
            "subtasks": [
                {
                    "id": "s1",
                    "title": title,
                    "description": description,
                    "capability": capability,
                    "depends_on": [],
                    "requires_approval": False,
                }
            ]
        },
        available,
        8,
    )


def test_narrow_capability_demoted_without_text_evidence() -> None:
    """B1 真链路事故：检查代码目录被误判 disk_usage，无证据 → 降回通用。

    原句「检查 src/api 目录并给出三行结论」没有任何磁盘语义。旧实现直接采纳
    模型的 disk_usage，三个子任务各跑一次 df -h，产出与目标无关仍判成功。
    """
    available = {"disk_usage", "general_task", "code_analysis"}
    plans = _validate_one(
        "disk_usage",
        "检查 api 目录",
        "阅读 src/api 子包并给出三行结论",
        available,
    )
    assert plans[0].capability == "general_task"


def test_narrow_capability_kept_with_text_evidence() -> None:
    """真问磁盘空间时，disk_usage 有字面证据，保留不被误降。"""
    available = {"disk_usage", "general_task"}
    plans = _validate_one(
        "disk_usage",
        "查看磁盘剩余空间",
        "看看本机磁盘还剩多少可用空间",
        available,
    )
    assert plans[0].capability == "disk_usage"


def test_narrow_capability_code_words_demoted_to_general() -> None:
    """代码类任务被误给 disk_usage 时，降回 general_task 交给代码 Agent。

    文本含「代码/目录/审查」但没有磁盘字面证据 —— 判据只有这一条，
    保留 disk_usage 就会重演「三个 df -h 冒充审查结果」的事故。
    """
    available = {"disk_usage", "general_task", "code_analysis"}
    plans = _validate_one(
        "disk_usage",
        "审查代码结构",
        "读取模块代码并给出重构建议",
        available,
    )
    assert plans[0].capability == "general_task"


@pytest.mark.parametrize(
    "capability,title,expected",
    [
        ("process_list", "查看进程", "process_list"),
        ("git_status", "看 git 状态", "git_status"),
        ("system_info", "查看系统信息", "system_info"),
        ("process_list", "分析数据", "general_task"),
        ("git_status", "整理文档", "general_task"),
    ],
)
def test_narrow_capability_evidence_matrix(
    capability: str, title: str, expected: str
) -> None:
    """多组能力 × 文本证据的组合，锁定双向判定口径。"""
    available = {
        "process_list",
        "git_status",
        "system_info",
        "disk_usage",
        "general_task",
    }
    plans = _validate_one(capability, title, title, available)
    assert plans[0].capability == expected



# ------------------------------------------- 工作目录：把中文短语当目录（P1，2026-12-09）


@pytest.mark.parametrize(
    "phrase",
    ["/挂载点的总容量", "/分区的总容量", "/构建版本", "/磁盘的容量", "/不建议的判定"],
)
def test_accept_declared_drops_chinese_phrase(phrase: str) -> None:
    """库里真实出现过的误判值：单段中文短语不能被当成目录下发。"""
    assert planner._accept_declared_working_directory(phrase) is None


def test_accept_declared_keeps_multisegment_chinese_path() -> None:
    """多段中文路径是合法的远端路径（`/Users/张三/项目`），不能误杀。"""
    target = "/Users/张三/项目"
    assert planner._accept_declared_working_directory(target) == target


def test_accept_declared_keeps_existing_dir(tmp_path: Path) -> None:
    """本机存在的目录原样保留（最有用的那一档）。"""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    assert planner._accept_declared_working_directory(str(workdir)) == str(workdir)


def test_infer_drops_chinese_phrase() -> None:
    """从文本推断时，中文短语不会再被当成工作目录。"""
    assert planner._resolve_inferred_working_directory(["/分区的总容量"]) is None
    assert planner._resolve_inferred_working_directory(["磁盘还剩多少"]) is None


async def test_plan_drops_chinese_phrase_working_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型把短语填进 working_directory 时，留空而不是下发一个不存在的目录。"""
    _use_llm(monkeypatch, [_plan_with_directory("/挂载点的总容量")])

    work = await planner.plan_subtasks(
        "查看本机磁盘还剩多少空间", agent_capabilities={"code_analysis"}
    )

    assert work.working_directory is None
