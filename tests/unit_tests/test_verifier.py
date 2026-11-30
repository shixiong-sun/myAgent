"""验证器单元测试：没通过验证的任务不许标成功。"""

from __future__ import annotations

from agent.schemas.enums import TaskStatus
from agent.services.verifier import verify_plan, verify_step


def _step(capability: str, output: str, exit_code: int = 0, status: str = "done") -> dict:
    return {
        "seq": 1,
        "capability": capability,
        "status": status,
        "exit_code": exit_code,
        "output": output,
    }


def test_system_info_pass() -> None:
    """正常的系统信息输出算通过。"""
    verdict = verify_step(
        _step("system.info", "OS：Darwin 23.6\nCPU：arm，8 核\n内存：8GB")
    )
    assert verdict.ok


def test_system_info_too_short() -> None:
    """输出过短判定失败（说明采集没成功）。"""
    assert not verify_step(_step("system.info", "OK")).ok


def test_disk_requires_percent() -> None:
    """磁盘信息里必须有百分比，否则说明命令输出异常。"""
    assert not verify_step(_step("disk.usage", "Filesystem Size Used Avail")).ok
    assert verify_step(_step("disk.usage", "/dev/disk1 234Gi 120Gi 48Gi 72% /")).ok


def test_git_requires_branch() -> None:
    """git 输出里没有分支信息说明路径不对。"""
    assert not verify_step(_step("git.status", "仓库路径：/tmp\n错误：not a git repository")).ok
    assert verify_step(_step("git.status", "仓库根：/tmp/x\n分支：main\n未提交改动：0 项")).ok


def test_nonzero_exit_code_fails() -> None:
    """退出码非 0 直接失败。"""
    assert not verify_step(_step("system.info", "OS：Darwin 23.6\nCPU：arm", exit_code=1)).ok


def test_empty_output_fails() -> None:
    """输出为空无法证明成功。"""
    assert not verify_step(_step("system.info", "")).ok


def test_all_ok_gives_succeeded() -> None:
    """全部通过 → SUCCEEDED。"""
    outcome = verify_plan(
        [
            _step("system.info", "OS：Darwin 23.6\nCPU：arm，8 核"),
            _step("disk.usage", "/dev/disk1 234Gi 120Gi 48Gi 72% /"),
        ]
    )
    assert outcome.ok
    assert outcome.status is TaskStatus.SUCCEEDED


def test_partial_when_some_fail() -> None:
    """部分失败 → PARTIAL。"""
    outcome = verify_plan(
        [
            _step("system.info", "OS：Darwin 23.6\nCPU：arm，8 核"),
            _step("disk.usage", ""),
        ]
    )
    assert not outcome.ok
    assert outcome.status is TaskStatus.PARTIAL


def test_all_fail_gives_failed() -> None:
    """全失败 → FAILED。"""
    outcome = verify_plan([_step("disk.usage", "")])
    assert outcome.status is TaskStatus.FAILED
