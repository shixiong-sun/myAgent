"""自我维护（阶段 8）：让 myAgent 能体检自己的仓库，并把问题变成可审核的提案。

严格边界（用户规则第 12/13 条）：
    这个模块**只读**仓库，**不改**代码、**不合并**、**不发布**。
    唯一会写的地方是「按提案建一个 git 分支引用」（``git branch``，不切工作区、
    不动任何文件），且默认关闭，必须显式打开 ``MAINTENANCE_ALLOW_BRANCH``。
    真正的代码修改仍由 Claude Code / Codex 在人工批准后执行。

为什么不直接调度 Agent 改代码：
    无人值守运行里自动改源码风险不可控（改坏了没人能立刻发现）。所以这里
    产出提案 + 报告 + 分支名，等用户在看板上点批准之后再由执行器接手。
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.config.settings import PROJECT_ROOT, get_settings
from agent.core.logging import get_logger
from agent.core.utils import new_id, truncate, utcnow
from agent.db.models import MaintenancePlan

logger = get_logger(__name__)

# 扫描时跳过的目录（体积大且与代码质量无关）
# 注意 .worktrees：git worktree 里是整套仓库副本，不跳过会把行数/文件数放大几倍，
# 而且告警样本会指着副本文件，让人去改根本不存在于主工作区的地方。
_SKIP_DIRS = {
    ".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".worktrees", ".workbuddy", ".tox", ".eggs",
    ".direnv", ".claude", "data", "dist", "build", ".idea", ".vscode", "raw",
}
# 目录名含这些子串也跳过（site-packages / *.egg-info 等依赖目录）
_SKIP_DIR_PARTS = ("site-packages", ".egg-info")
# 待办标记
_TODO_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b")
# 单文件超过这么多行就值得关注（拆模块的信号）
_LARGE_FILE_LINES = 800
# 每个标记最多带出的上下文行数
_TODO_CONTEXT_MAX = 60

# 默认门禁（按仓库实际配置；命令行会被 shlex 切成 argv，绝不过 shell）
_DEFAULT_GATES: tuple[tuple[str, str], ...] = (
    ("ruff", "uv run ruff check src/ tests/ migrations/"),
    ("mypy", "uv run mypy --strict src/"),
    ("pytest", "uv run pytest -q"),
)


def repo_root() -> Path:
    """被体检的仓库根（默认本仓库，可用配置指向别的项目）。"""
    configured = get_settings().maintenance_repo_path.strip()
    return Path(configured).expanduser().resolve() if configured else PROJECT_ROOT


def _skip_parts(parts: tuple[str, ...]) -> bool:
    """按「相对仓库根」的路径分段判断是否跳过。

    必须用相对分段：仓库本身可能就装在 /build/ 或 /data/ 下面，
    拿绝对路径判断会把人家的仓库整体跳过。
    """
    for part in parts:
        if part in _SKIP_DIRS:
            return True
        if any(marker in part for marker in _SKIP_DIR_PARTS):
            return True
    return False


def _iter_source_files(root: Path) -> list[Path]:
    """列出参与体检的文件（.py/.toml/.md/.yaml/.yml），跳过目录黑名单。"""
    out: list[Path] = []
    suffixes = {".py", ".toml", ".md", ".yaml", ".yml"}
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        if _skip_parts(path.relative_to(root).parts):
            continue
        out.append(path)
    return out


def scan_repository(root: Path) -> dict[str, Any]:
    """只读扫描：规模、待办标记、大文件、测试文件数。不执行任何命令。"""
    files = _iter_source_files(root)
    py_files = [path for path in files if path.suffix == ".py"]
    total_lines = 0
    todos: list[dict[str, Any]] = []
    large_files: list[dict[str, Any]] = []
    for path in py_files:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        total_lines += len(lines)
        rel = str(path.relative_to(root))
        if len(lines) > _LARGE_FILE_LINES:
            large_files.append({"path": rel, "lines": len(lines)})
        for number, line in enumerate(lines, start=1):
            if _TODO_RE.search(line) and len(todos) < _TODO_CONTEXT_MAX:
                todos.append(
                    {"path": rel, "line": number, "text": line.strip()[:160]}
                )
    tests = [path for path in py_files if "test" in path.parts or path.name.startswith("test_")]
    large_files.sort(key=lambda item: item["lines"], reverse=True)
    return {
        "root": str(root),
        "at": utcnow().isoformat(),
        "files": {
            "total": len(files),
            "python": len(py_files),
            "tests": len(tests),
        },
        "lines": {"python": total_lines},
        "todos": todos,
        "todo_count": len(todos),
        "large_files": large_files[:20],
        "has_pyproject": (root / "pyproject.toml").is_file(),
        "has_tests_dir": (root / "tests").is_dir(),
    }


async def _run_one_gate(name: str, command: str, cwd: Path, timeout: int) -> dict[str, Any]:
    """跑一个门禁命令（无 shell、限时、输出截断保留尾部）。

    注意 env：门禁必须衡量「仓库本身」，不能继承服务进程的运行期配置。
    实测（本机 2026-12-09）在服务里直接继承时会因为 ``ALLOWED_ROOTS=/tmp``
    让依赖默认允许目录的测试变红，从而得出「仓库有问题」的错误结论。
    """
    argv = shlex.split(command)
    if not argv:
        return {"name": name, "command": command, "ok": False, "error": "命令为空"}
    started = time.monotonic()
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=gate_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        return {
            "name": name,
            "command": command,
            "ok": False,
            "error": f"超时（{timeout}s）",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    except OSError as exc:
        return {
            "name": name,
            "command": command,
            "ok": False,
            "error": f"启动失败：{exc}",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    out = stdout.decode("utf-8", errors="replace")
    err = stderr.decode("utf-8", errors="replace")
    return {
        "name": name,
        "command": command,
        "exit_code": process.returncode,
        "ok": process.returncode == 0,
        # 只留尾部：门禁失败信息在最后，前面的进度行没什么价值
        "stdout_tail": truncate(out[-8000:] if len(out) > 8000 else out, 8000),
        "stderr_tail": truncate(err[-4000:] if len(err) > 4000 else err, 4000),
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


# 跑门禁时要剥掉的环境变量：这些是「服务怎么配的」，不是「仓库长什么样」。
# 如果继承了它们，同一个仓库在服务器里跑门禁和在终端里跑会得出不同结论。
_GATE_ENV_STRIP = (
    "ALLOWED_ROOTS",
    "DATABASE_URL",
    "API_TOKEN",
    "NOTIFY_CHANNEL",
    "HEALTH_CHECK_INTERVAL_SECONDS",
    "AUTOMATION_POLL_SECONDS",
    "MAINTENANCE_REPO_PATH",
    "MAINTENANCE_ALLOW_BRANCH",
    "MAINTENANCE_GATE_TIMEOUT_SECONDS",
    "MAINTENANCE_GATE_COMMANDS",
)


def gate_env() -> dict[str, str]:
    """门禁子进程的环境：保留 PATH/HOME 等，剥掉服务自身的运行期配置。"""
    env = {key: value for key, value in os.environ.items() if key not in _GATE_ENV_STRIP}
    # 绝大多数测试/工具默认 UTF-8 输出；显式设一下让解码稳定
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def gate_commands() -> list[tuple[str, str]]:
    """门禁清单：配置了就用配置的，否则用仓库默认三件套。"""
    configured = get_settings().maintenance_gate_commands.strip()
    if not configured:
        return list(_DEFAULT_GATES)
    gates: list[tuple[str, str]] = []
    for item in configured.split(";"):
        item = item.strip()
        if not item:
            continue
        name, _, command = item.partition("=")
        if command:
            gates.append((name.strip(), command.strip()))
        else:
            gates.append((item.split()[0], item))
    return gates


async def run_gates(root: Path, gates: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    """依次跑门禁，返回逐项结果与总体结论。"""
    timeout = max(30, int(get_settings().maintenance_gate_timeout_seconds))
    items = []
    for name, command in (gates or gate_commands()):
        items.append(await _run_one_gate(name, command, root, timeout))
    return {
        "at": utcnow().isoformat(),
        "ok": all(item.get("ok") for item in items) if items else False,
        "gates": items,
    }


def _branch_name(at: datetime) -> str:
    """提案用的分支名：chore/self-maintenance-YYYYMMDD-HHMM。"""
    return f"chore/self-maintenance-{at.strftime('%Y%m%d-%H%M')}"


def build_plan(scan: dict[str, Any], gates: dict[str, Any] | None) -> dict[str, Any]:
    """把扫描结果变成「可审核的维护提案」：动作清单 + 风险 + 验收口径。"""
    actions: list[dict[str, Any]] = []
    if not scan["has_pyproject"]:
        actions.append(
            {"id": "a1", "title": "补 pyproject.toml", "reason": "仓库根没有工程配置，门禁无法固定"}
        )
    if not scan["has_tests_dir"]:
        actions.append(
            {"id": "a2", "title": "补测试目录", "reason": "没有 tests/ 目录，改动无法回归"}
        )
    if scan["todo_count"]:
        actions.append(
            {
                "id": "a3",
                "title": "清理或登记待办标记",
                "reason": f"发现 {scan['todo_count']} 处 TODO/FIXME，需要逐个确认是「该做」还是「删掉」",
                "samples": [f"{item['path']}:{item['line']}" for item in scan["todos"][:5]],
            }
        )
    if scan["large_files"]:
        top = scan["large_files"][0]
        actions.append(
            {
                "id": "a4",
                "title": "拆分超大模块",
                "reason": f"{top['path']} 有 {top['lines']} 行，职责可能过载",
                "samples": [item["path"] for item in scan["large_files"][:5]],
            }
        )
    failing = [item["name"] for item in (gates or {}).get("gates", []) if not item.get("ok")]
    if failing:
        actions.append(
            {
                "id": "a5",
                "title": "修门禁失败项",
                "reason": "以下门禁未通过：" + ", ".join(failing),
                "samples": failing,
            }
        )

    risk = "low"
    if any(item["id"] in {"a4", "a5"} for item in actions):
        risk = "medium"
    return {
        "title": "自我维护提案",
        "branch": _branch_name(utcnow()),
        "risk_level": risk,
        "actions": actions,
        "steps": [
            "1. 在独立分支上修改（不改 main）",
            "2. 每次改动后跑 ruff / mypy / pytest 三件套",
            "3. 生成变更报告（改了什么、为什么、测试结果）",
            "4. 等用户在控制中心批准后再合并，绝不自动发布",
        ],
        "auto_execute": False,
    }


def render_report(scan: dict[str, Any], gates: dict[str, Any] | None, plan: dict[str, Any]) -> str:
    """生成 Markdown 变更/体检报告（给人看的最终产物）。"""
    lines = [
        f"# 自我维护报告（{scan['at']}）",
        "",
        f"- 仓库：`{scan['root']}`",
        f"- 文件：{scan['files']['total']} 个（Python {scan['files']['python']}，测试 {scan['files']['tests']}）",
        f"- Python 代码行数：{scan['lines']['python']}",
        f"- 待办标记：{scan['todo_count']}",
        f"- 建议分支：`{plan['branch']}`　风险：{plan['risk_level']}",
        "",
        "## 门禁结果",
    ]
    if gates:
        for item in gates.get("gates", []):
            status = "通过" if item.get("ok") else "失败"
            lines.append(
                f"- {item['name']}：{status}（{item.get('duration_ms', 0)} ms，"
                f"`{item['command']}`）"
            )
            if item.get("error"):
                lines.append(f"  - 错误：{item['error']}")
    else:
        lines.append("- 本次未跑门禁（仅静态扫描）")
    lines += ["", "## 建议动作"]
    if plan["actions"]:
        for action in plan["actions"]:
            lines.append(f"- **{action['title']}**：{action['reason']}")
            for sample in action.get("samples") or []:
                lines.append(f"  - `{sample}`")
    else:
        lines.append("- 没有发现需要处理的问题")
    lines += ["", "## 执行步骤", *[f"- {step}" for step in plan["steps"]]]
    return "\n".join(lines) + "\n"


async def create_branch(root: Path, branch: str) -> dict[str, Any]:
    """建一个分支引用（等价 `git branch <name>`：不切工作区、不动文件）。

    默认关闭：未打开 ``MAINTENANCE_ALLOW_BRANCH`` 时只回报意图，不执行。
    """
    if not get_settings().maintenance_allow_branch:
        return {
            "ok": False,
            "blocked": True,
            "reason": "未开启 MAINTENANCE_ALLOW_BRANCH，只记录建议分支名，不落库到 git",
        }
    # 只允许规范的分支名，避免把命令拼出别的语义
    if not re.fullmatch(r"[A-Za-z0-9._/-]{3,80}", branch):
        return {"ok": False, "error": f"分支名不合法：{branch}"}
    process = await asyncio.create_subprocess_exec(
        "git", "branch", branch, cwd=str(root),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        return {"ok": False, "error": stderr.decode("utf-8", errors="replace").strip()}
    return {"ok": True, "branch": branch, "stdout": stdout.decode("utf-8", errors="replace").strip()}


async def git_snapshot(root: Path) -> dict[str, Any]:
    """只读 git 快照：当前分支 / 脏文件数 / 最近提交。"""
    async def run(*args: str) -> str:
        process = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(root),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await process.communicate()
        return stdout.decode("utf-8", errors="replace").strip()

    branch = await run("branch", "--show-current")
    status = await run("status", "--porcelain")
    log = await run("log", "--oneline", "-5")
    return {
        "branch": branch,
        "dirty_files": len([line for line in status.splitlines() if line.strip()]),
        "recent_commits": log.splitlines(),
    }


class MaintenanceService:
    """提案的持久化与生命周期（proposed → approved/rejected）。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定一个会话。"""
        self.session = session

    async def propose(
        self, *, run_quality_gates: bool = True, persist: bool = True
    ) -> MaintenancePlan:
        """体检仓库并落一条提案（默认连门禁一起跑）。"""
        root = repo_root()
        scan = scan_repository(root)
        gates = await run_gates(root) if run_quality_gates else None
        plan = build_plan(scan, gates)
        report = render_report(scan, gates, plan)

        record = MaintenancePlan(
            id=new_id("maint"),
            status="proposed",
            title=plan["title"],
            branch=plan["branch"],
            risk_level=plan["risk_level"],
            findings={"scan": scan, "gates": gates, "git": await git_snapshot(root)},
            plan=plan,
            report=report,
        )
        if persist:
            self.session.add(record)
            await self.session.flush()
        return record

    async def get(self, plan_id: str) -> MaintenancePlan | None:
        """按 ID 取提案。"""
        return await self.session.get(MaintenancePlan, plan_id)

    async def list_plans(self, limit: int = 20, status: str | None = None) -> list[MaintenancePlan]:
        """列提案（新→旧）。"""
        query = select(MaintenancePlan).order_by(MaintenancePlan.created_at.desc()).limit(limit)
        if status:
            query = query.where(MaintenancePlan.status == status)
        return list((await self.session.scalars(query)).all())

    async def approve(self, plan_id: str, *, comment: str = "") -> dict[str, Any]:
        """人工批准：建分支引用（默认关闭）+ 标记 approved。仍不改一行代码。"""
        record = await self.get(plan_id)
        if record is None:
            raise ValueError(f"提案不存在：{plan_id}")
        if record.status != "proposed":
            raise ValueError(f"提案当前状态是 {record.status}，不能重复批准")

        branch_result = await create_branch(repo_root(), record.branch)
        record.status = "approved"
        record.updated_at = utcnow()
        findings = dict(record.findings or {})
        findings["approval"] = {
            "comment": comment,
            "branch_result": branch_result,
            "at": utcnow().isoformat(),
        }
        record.findings = findings
        await self.session.flush()
        return {"plan_id": plan_id, "branch": record.branch, "branch_result": branch_result}

    async def reject(self, plan_id: str, *, comment: str = "") -> MaintenancePlan:
        """驳回提案（只有 proposed 能驳回：批准过的不能被静默改写成驳回）。"""
        record = await self.get(plan_id)
        if record is None:
            raise ValueError(f"提案不存在：{plan_id}")
        if record.status != "proposed":
            raise ValueError(f"提案当前状态是 {record.status}，不能再驳回")
        record.status = "rejected"
        record.updated_at = utcnow()
        findings = dict(record.findings or {})
        findings["rejection"] = {"comment": comment, "at": utcnow().isoformat()}
        record.findings = findings
        await self.session.flush()
        return record
