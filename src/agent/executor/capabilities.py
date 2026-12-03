"""本地能力（Capability）：执行器真正干活的地方。

设计约束：
    - 每个能力自己负责参数校验和「怎么采集」，返回统一结构；
    - 一律不设 shell=True，避免命令注入；
    - 输出里带上人类可读的关键字段，验证器和汇报都要用；
    - 能力清单会上报给云端，模型只看这份清单来规划 —— 所以 description 要写得像
      「给模型看的说明书」。
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agent.executor.sandbox import SandboxError, check_command, clamp_text, resolve_path


@dataclass
class Capability:
    """一项能力的元信息 + 实现。"""

    name: str
    description: str
    risk_level: str
    parameters: dict[str, str]
    handler: Callable[[dict[str, Any]], CapabilityResult]
    timeout_seconds: int = 60


@dataclass
class CapabilityResult:
    """执行结果（会被原样塞进 task.result 消息）。"""

    ok: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def to_payload(self, seq: int) -> dict[str, Any]:
        """转成 WS 消息 payload。"""
        return {
            "seq": seq,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stdout": clamp_text(self.stdout),
            "stderr": clamp_text(self.stderr, 4000),
            "duration_ms": self.duration_ms,
            "evidence": self.evidence,
        }


def _run(cmd: list[str], timeout: int = 30, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """统一跑子进程：不经过 shell，捕获输出，带超时。

    解码必须容错（errors="replace"）：进程名、路径里出现非 UTF-8 字节是常态
    （macOS 上随便一个 App 的中文/emoji 进程名就可能带坏字节），
    用 `text=True` 的默认严格解码会让整条命令抛 UnicodeDecodeError ——
    现象是 `ps` 明明跑成功了，能力却报「执行异常」。
    """
    return subprocess.run(  # noqa: S603 - 参数已由调用方校验，且不使用 shell
        cmd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
        check=False,
    )


# ====================================================================
# 各能力实现
# ====================================================================


def _memory_total_gb() -> float:
    """读物理内存总量（macOS: sysctl -n hw.memsize）。"""
    try:
        out = _run(["sysctl", "-n", "hw.memsize"], timeout=5).stdout.strip()
        return round(int(out) / (1024**3), 1)
    except Exception:  # noqa: BLE001 - 采集失败不该让整个能力失败
        return 0.0


def _memory_free_gb() -> float:
    """估算可用内存：解析 vm_stat 的 free + inactive 页。

    macOS 没有 /proc/meminfo，只能用 vm_stat。页大小在新机器上是 16384。
    """
    try:
        out = _run(["vm_stat"], timeout=5).stdout
        page_size = 16384
        free_pages = inactive_pages = 0
        for line in out.splitlines():
            if line.startswith("Mach Virtual Memory Statistics"):
                # 第一行里带 page size：page size of 16384 bytes
                parts = line.split("page size of")
                if len(parts) == 2:
                    page_size = int(parts[1].split("bytes")[0].strip())
            elif "Pages free" in line:
                free_pages = int(line.split(":")[1].strip().rstrip("."))
            elif "Pages inactive" in line:
                inactive_pages = int(line.split(":")[1].strip().rstrip("."))
        return round((free_pages + inactive_pages) * page_size / (1024**3), 1)
    except Exception:  # noqa: BLE001
        return 0.0


def capability_system_info(params: dict[str, Any]) -> CapabilityResult:
    """采集系统概况：系统版本、CPU、内存、主机名、运行时长。"""
    started = time.perf_counter()
    lines: list[str] = []
    lines.append(f"主机名：{platform.node()}")
    lines.append(f"OS：{platform.system()} {platform.release()}（{platform.machine()}）")

    # macOS 版本号（比 platform.release 详细）
    try:
        sw_vers = _run(["sw_vers"], timeout=5).stdout.strip()
        if sw_vers:
            for row in sw_vers.splitlines():
                lines.append(f"  {row}")
    except Exception:  # noqa: BLE001
        pass

    cpu_count = os.cpu_count() or 0
    lines.append(f"CPU：{platform.processor() or platform.machine()}，{cpu_count} 个逻辑核心")
    lines.append(f"内存：总计 {_memory_total_gb()} GB，可用约 {_memory_free_gb()} GB")

    try:
        uptime = _run(["uptime"], timeout=5).stdout.strip()
        lines.append(f"运行时长：{uptime}")
    except Exception:  # noqa: BLE001
        pass

    stdout = "\n".join(lines)
    duration = int((time.perf_counter() - started) * 1000)
    return CapabilityResult(
        ok=True,
        exit_code=0,
        stdout=stdout,
        duration_ms=duration,
        evidence=[{"kind": "stdout", "content": clamp_text(stdout, 4000)}],
    )


def capability_disk_usage(params: dict[str, Any]) -> CapabilityResult:
    """查看磁盘使用情况（df -h）。

    这里刻意不走 resolve_path 的目录白名单：df 只读取文件系统的元数据，
    不读任何文件内容，而且用户往往想看的是 / 或外接盘。
    """
    started = time.perf_counter()
    target = str(params.get("path") or "/")
    path = Path(target).expanduser()
    if not path.exists():
        raise SandboxError(f"路径不存在：{path}")
    proc = _run(["df", "-h", str(path)], timeout=15)
    stdout = proc.stdout
    duration = int((time.perf_counter() - started) * 1000)
    return CapabilityResult(
        ok=proc.returncode == 0,
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=proc.stderr,
        duration_ms=duration,
        evidence=[{"kind": "stdout", "content": clamp_text(stdout, 4000)}],
    )


def capability_process_list(params: dict[str, Any]) -> CapabilityResult:
    """列出 CPU 占用最高的进程（默认前 15 个）。"""
    started = time.perf_counter()
    limit = int(params.get("limit") or 15)
    limit = max(1, min(limit, 50))
    proc = _run(["ps", "-Ao", "pid,comm,%cpu,%mem", "-r"], timeout=15)
    lines = proc.stdout.splitlines()
    head = lines[:1]
    body = lines[1 : limit + 1]
    stdout = "\n".join(head + body)
    duration = int((time.perf_counter() - started) * 1000)
    return CapabilityResult(
        ok=proc.returncode == 0,
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=proc.stderr,
        duration_ms=duration,
        evidence=[{"kind": "stdout", "content": clamp_text(stdout, 4000)}],
    )


def capability_git_status(params: dict[str, Any]) -> CapabilityResult:
    """看某个 git 仓库的分支、改动与最近提交。"""
    started = time.perf_counter()
    path = resolve_path(str(params.get("path") or "~"), must_exist=True)
    if shutil.which("git") is None:
        raise SandboxError("本机没有安装 git")

    lines: list[str] = [f"仓库路径：{path}"]
    top = _run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], timeout=15)
    if top.returncode != 0:
        lines.append("不是 git 仓库（git rev-parse 失败）")
        lines.append(top.stderr.strip())
        duration = int((time.perf_counter() - started) * 1000)
        return CapabilityResult(False, top.returncode, "\n".join(lines), top.stderr, duration,
                                [{"kind": "stdout", "content": "\n".join(lines)}])

    lines.append(f"仓库根：{top.stdout.strip()}")

    branch = _run(["git", "-C", str(path), "branch", "--show-current"], timeout=15)
    lines.append(f"分支：{branch.stdout.strip() or '（detached HEAD）'}")

    status = _run(["git", "-C", str(path), "status", "--short"], timeout=20)
    changes = [row for row in status.stdout.splitlines() if row.strip()]
    lines.append(f"未提交改动：{len(changes)} 项")
    lines.extend(f"  {row}" for row in changes[:20])

    last = _run(["git", "-C", str(path), "log", "-1", "--oneline"], timeout=15)
    lines.append(f"最近提交：{last.stdout.strip() or '（无提交）'}")

    stdout = "\n".join(lines)
    duration = int((time.perf_counter() - started) * 1000)
    return CapabilityResult(
        ok=True,
        exit_code=0,
        stdout=stdout,
        duration_ms=duration,
        evidence=[{"kind": "stdout", "content": clamp_text(stdout, 4000)}],
    )


def capability_file_read(params: dict[str, Any]) -> CapabilityResult:
    """读一个文本文件（默认只读前 4000 字节，够看配置和小日志）。"""
    started = time.perf_counter()
    path = resolve_path(str(params.get("path") or ""), must_exist=True)
    max_bytes = int(params.get("max_bytes") or 4000)
    max_bytes = max(1, min(max_bytes, 20000))

    if path.is_dir():
        listing = sorted(p.name for p in path.iterdir())[:50]
        stdout = f"目录 {path} 下有 {len(listing)} 个条目：\n" + "\n".join(listing)
        duration = int((time.perf_counter() - started) * 1000)
        return CapabilityResult(True, 0, stdout, "", duration,
                                [{"kind": "stdout", "content": clamp_text(stdout, 4000)}])

    data = path.read_bytes()[:max_bytes]
    stdout = data.decode("utf-8", errors="replace")
    duration = int((time.perf_counter() - started) * 1000)
    stdout = f"文件：{path}（读取 {len(data)} 字节）\n{stdout}"
    return CapabilityResult(
        ok=True,
        exit_code=0,
        stdout=stdout,
        duration_ms=duration,
        evidence=[{"kind": "file", "content": clamp_text(stdout, 4000)}],
    )


def capability_shell_run(params: dict[str, Any]) -> CapabilityResult:
    """在沙箱白名单内跑一条命令（只读类命令）。"""
    started = time.perf_counter()
    command = str(params.get("command") or "")
    cwd = resolve_path(str(params.get("cwd") or "~"), must_exist=True)
    # 不走 shell，就没有 ~ 展开，这里逐个参数手动展开（比如 `ls ~` 要变成 `ls /Users/xxx`）
    parts = [os.path.expanduser(part) for part in check_command(command)]
    proc = _run(parts, timeout=int(params.get("timeout") or 30), cwd=cwd)
    duration = int((time.perf_counter() - started) * 1000)
    stdout = f"$ {command}\n{proc.stdout}"
    return CapabilityResult(
        ok=proc.returncode == 0,
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=proc.stderr,
        duration_ms=duration,
        evidence=[{"kind": "stdout", "content": clamp_text(stdout, 4000)}],
    )


# ====================================================================
# 能力注册表
# ====================================================================

CAPABILITIES: dict[str, Capability] = {
    "system.info": Capability(
        name="system.info",
        description="采集本机概况：系统版本、CPU 核心数、内存总量与可用量、主机名、运行时长",
        risk_level="low",
        parameters={},
        handler=capability_system_info,
    ),
    "disk.usage": Capability(
        name="disk.usage",
        description="查看磁盘容量与使用率（df -h），可指定挂载点或目录",
        risk_level="low",
        parameters={"path": "目录或挂载点，默认 /"},
        handler=capability_disk_usage,
    ),
    "process.list": Capability(
        name="process.list",
        description="列出 CPU 占用最高的进程（默认前 15 个）",
        risk_level="low",
        parameters={"limit": "返回条数，默认 15"},
        handler=capability_process_list,
    ),
    "git.status": Capability(
        name="git.status",
        description="查看某个 git 仓库的当前分支、未提交改动数量与最近一次提交",
        risk_level="low",
        parameters={"path": "仓库目录路径，默认用户主目录"},
        handler=capability_git_status,
    ),
    "file.read": Capability(
        name="file.read",
        description="读取一个文本文件的内容（只读，默认前 4000 字节）；给目录则列出条目",
        risk_level="medium",
        parameters={"path": "文件路径（必填）", "max_bytes": "最多读取字节数，默认 4000"},
        handler=capability_file_read,
    ),
    "shell.run": Capability(
        name="shell.run",
        description="执行一条只读命令（受白名单限制，如 ls/cat/df/ps/git/uptime）",
        risk_level="medium",
        parameters={"command": "完整命令行（必填）", "cwd": "工作目录，默认主目录"},
        handler=capability_shell_run,
    ),
}


def capability_infos() -> list[dict[str, Any]]:
    """生成上报给云端的能力清单（device.register 用）。"""
    return [
        {
            "name": cap.name,
            "description": cap.description,
            "risk_level": cap.risk_level,
            "parameters": cap.parameters,
        }
        for cap in CAPABILITIES.values()
    ]


def validate_parameters(capability: str, params: dict[str, Any]) -> None:
    """按能力校验参数类型与取值范围（比「模型说什么就执行什么」多一层）。

    为什么要单独做：
        参数来自模型生成的方案，云端只校验结构，不校验语义。
        这里把「明显不该出现的类型/越界值」在动手前拦掉，
        报错信息同时进证据，用户能看到到底是哪一步不合法。

    Raises:
        SandboxError: 参数不合法（会被 execute 转成失败结果，不会崩执行器）。
    """
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise SandboxError("参数必须是 JSON 对象")

    def _as_str(name: str, required: bool, max_len: int = 500) -> str:
        """取一个字符串参数。"""
        value = params.get(name)
        if value is None or value == "":
            if required:
                raise SandboxError(f"缺少必填参数 {name}")
            return ""
        if not isinstance(value, str):
            raise SandboxError(f"参数 {name} 必须是字符串，收到 {type(value).__name__}")
        if len(value) > max_len:
            raise SandboxError(f"参数 {name} 过长（>{max_len} 字符）")
        return value

    def _as_int(name: str, default: int, low: int, high: int) -> int:
        """取一个整数参数，并把范围夹到 [low, high]。"""
        value = params.get(name)
        if value is None or value == "":
            return default
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise SandboxError(f"参数 {name} 必须是整数，收到 {value!r}") from exc
        return max(low, min(number, high))

    if capability == "shell.run":
        _as_str("command", required=True, max_len=500)
        _as_str("cwd", required=False, max_len=300)
    elif capability == "file.read":
        _as_str("path", required=True, max_len=300)
        _as_int("max_bytes", 4000, 1, 20000)
    elif capability == "disk.usage":
        _as_str("path", required=False, max_len=300)
    elif capability == "process.list":
        _as_int("limit", 15, 1, 100)
    elif capability == "git.status":
        _as_str("path", required=False, max_len=300)
    # 其余能力无参数，多传的键直接忽略（不因为模型多写一个空字段就判失败）


def execute(capability: str, params: dict[str, Any]) -> CapabilityResult:
    """执行一个能力。所有异常都转成失败结果，绝不让执行器崩掉。"""
    cap = CAPABILITIES.get(capability)
    if cap is None:
        return CapabilityResult(False, 126, "", f"未知能力：{capability}（本机支持：{', '.join(CAPABILITIES)}）")

    started = time.perf_counter()
    try:
        validate_parameters(capability, params or {})
        result = cap.handler(params or {})
        if result.duration_ms == 0:
            result.duration_ms = int((time.perf_counter() - started) * 1000)
        return result
    except SandboxError as exc:
        duration = int((time.perf_counter() - started) * 1000)
        return CapabilityResult(False, 126, "", f"沙箱拒绝：{exc}", duration)
    except subprocess.TimeoutExpired:
        duration = int((time.perf_counter() - started) * 1000)
        return CapabilityResult(False, 124, "", "命令执行超时", duration)
    except Exception as exc:  # noqa: BLE001 - 兜底
        duration = int((time.perf_counter() - started) * 1000)
        return CapabilityResult(False, 1, "", f"执行异常：{exc}", duration)
