"""B11 真实链路测试的公共工具：真子进程、真端口、真 SQLite。

为什么单独抽一个模块：
    test_real_server_e2e.py 要同时拉起 uvicorn、执行器和若干假 Agent；
    test_dispatcher_real_adapter.py 只需要其中「把 fake_agent 装成 claude」这一部分。
    两边共用同一份安装/清理逻辑，避免出现「一个测试清干净了、另一个留下孤儿」。

所有进程都用 start_new_session 放进独立进程组：
    假 Agent 是执行器/服务器的孙进程，只 terminate 直接子进程会留下孤儿；
    finally 里按进程组 SIGTERM → 等 5 秒 → SIGKILL，才能保证连跑 50 遍也不脏。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FAKE_AGENT_SOURCE = Path(__file__).resolve().parents[1] / "fakes" / "fake_agent.py"

E2E_API_TOKEN = "e2e_api_token"
E2E_DEVICE_TOKEN = "e2e_device_token"
E2E_DEVICE_ID = "e2e_mac"


# ---------------------------------------------------------------- 假 Agent
def install_fake_claude(tmp_path: Path) -> Path:
    """把 tests/fakes/fake_agent.py 复制成 <tmp>/bin/claude 并加执行权限。

    fake_agent 自带 shebang，且会按「自己被调用的名字」输出 claude 的 JSON 格式，
    所以复制（而不是符号链接）后它就是一个行为可控的真子进程可执行文件。
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    target = bin_dir / "claude"
    shutil.copyfile(FAKE_AGENT_SOURCE, target)
    target.chmod(0o755)
    return bin_dir


def write_agents_yaml(tmp_path: Path) -> Path:
    """写一份端到端用的 agents.yaml：一条本机 CLI + 一条 Host Agent。"""
    path = tmp_path / "agents.yaml"
    payload = {
        "agents": [
            {
                "id": "claude_code",
                "name": "Claude Code",
                "adapter_type": "cli",
                "capabilities": ["code_review", "code_analysis"],
                "config": {
                    "command": ["claude", "-p", "{prompt}", "--output-format", "json"],
                    "bash_args": ["--allowedTools", "Bash"],
                },
                "max_concurrency": 1,
                "timeout_seconds": 60,
            },
            {
                "id": "host_agent",
                "name": "Host Agent",
                "adapter_type": "host",
                "capabilities": ["file_operations"],
                # 云端只负责把 agent.run 下发给执行器；执行器按这条 command 在本机拉起。
                "config": {
                    "command": ["claude", "-p", "{prompt}", "--output-format", "json"],
                },
                "max_concurrency": 1,
                "timeout_seconds": 60,
            },
        ]
    }
    path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------- 端口 / 环境
def free_port() -> int:
    """让系统分配一个空闲端口（bind 后立刻释放，交给 uvicorn 使用）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_process_env(
    *,
    bin_dir: Path,
    agents_yaml: Path,
    db_path: Path,
    checkpoint_db: Path,
    idempotency_db: Path,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """构造服务器/执行器共用的环境变量（Popen 需要完整的 env）。"""
    env = dict(os.environ)
    env.update(
        {
            # PATH 前置 bin/：适配器的 shutil.which("claude") 必须命中假 Agent
            "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
            "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
            "AGENT_CONFIG_PATH": str(agents_yaml),
            "ORCHESTRATOR_MODE": "agents",
            "API_TOKEN": E2E_API_TOKEN,
            "DEVICE_TOKEN": E2E_DEVICE_TOKEN,
            "NOTIFY_CHANNEL": "log",
            "PYTHONUNBUFFERED": "1",
            # 关键：空 key 让 ChatOpenAI 在构造阶段就失败，汇总走代码兜底；
            # 否则 .env 里的真 key 会让子进程去打真实 API。
            "DEEPSEEK_API_KEY": "",
            "OPENAI_API_KEY": "",
            "CHECKPOINT_DB": str(checkpoint_db),
            "EXECUTOR_IDEMPOTENCY_DB": str(idempotency_db),
            # 假 Agent 的真实耗时：给「先订阅 SSE、再批准」留出稳定窗口
            "FAKE_AGENT_DEFAULT_SLEEP": "0.25",
        }
    )
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------- 进程管理
class ManagedProcess:
    """一个带日志文件、按进程组清理的真实子进程。"""

    def __init__(
        self,
        name: str,
        command: list[str],
        env: dict[str, str],
        log_path: Path,
    ) -> None:
        self.name = name
        self.log_path = log_path
        self._log_file = log_path.open("wb")
        self.proc = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        # start_new_session=True 后进程组 ID == 子进程 PID，孙进程也在这个组里
        self.pgid = self.proc.pid

    def alive(self) -> bool:
        """主进程是否还在跑。"""
        return self.proc.poll() is None

    def logs(self) -> str:
        """读取已落盘的服务器/执行器日志（失败时贴进断言）。"""
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "（日志文件不可读）"

    def _signal_group(self, sig: int) -> None:
        """给整个进程组发信号（组已不存在/已回收时静默）。

        macOS 上对「只剩僵尸 leader」的组调 killpg 会返回 EPERM 而不是 ESRCH，
        清理阶段这属于正常竞态，和「组已消失」一样忽略。
        """
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pgid, sig)

    def stop(self) -> None:
        """SIGTERM 整组 → 等 5 秒 → SIGKILL，确保不留孤儿进程。

        刻意先对「整个进程组」发 SIGTERM（而不是只 proc.terminate()）：
        假 Agent 是执行器/服务器的孙进程，只杀直接子进程会漏掉它们。
        等不到退出时再 SIGKILL；主进程已回收后补扫一次组，清掉残留孙进程。
        """
        if self.proc.poll() is None:
            self._signal_group(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.proc.poll() is None:
            # 极端情况下组信号没生效：至少保证直接子进程被强杀，再等一次
            with suppress(ProcessLookupError):
                self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        # 主进程可能已退出，但它拉起的假 Agent 仍留在组里：补一次强杀
        self._signal_group(signal.SIGKILL)
        self._log_file.close()


def start_uvicorn(port: int, env: dict[str, str], log_path: Path) -> ManagedProcess:
    """用当前解释器起一个真实 uvicorn（TCP 监听，不是 ASGITransport）。"""
    command = [
        sys.executable,
        "-c",
        (
            "import uvicorn; "
            f"uvicorn.run('agent.api.main:app', host='127.0.0.1', "
            f"port={port}, log_level='info')"
        ),
    ]
    return ManagedProcess("cloud", command, env, log_path)


def start_executor(
    url: str, env: dict[str, str], log_path: Path
) -> ManagedProcess:
    """起真实执行器子进程（python -m agent.executor）。"""
    command = [
        sys.executable,
        "-m",
        "agent.executor",
        "--url",
        url,
        "--device-id",
        E2E_DEVICE_ID,
    ]
    return ManagedProcess("executor", command, env, log_path)


def wait_for_health(
    process: ManagedProcess,
    base_url: str,
    token: str = "",
    *,
    predicate: Callable[[dict[str, Any]], bool] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """轮询 /health 直到就绪；进程提前退出或超时都直接失败并附带日志。"""
    deadline = time.monotonic() + timeout
    last = "尚未发出请求"
    headers = {"X-API-Token": token} if token else {}
    while time.monotonic() < deadline:
        if not process.alive():
            raise AssertionError(
                f"{process.name} 提前退出（exit={process.proc.returncode}）\n"
                f"--- {process.name} 日志 ---\n{process.logs()}"
            )
        try:
            response = httpx.get(
                f"{base_url}/health",
                headers=headers,
                timeout=2.0,
                trust_env=False,
            )
            if response.status_code == 200:
                data = response.json()
                if predicate is None or predicate(data):
                    return data
                last = f"health 未满足条件：{data}"
            else:
                last = f"HTTP {response.status_code}：{response.text[:300]}"
        except Exception as exc:  # noqa: BLE001 - 连接拒绝属于「还没起来」
            last = f"{type(exc).__name__}：{exc}"
        time.sleep(0.2)
    raise AssertionError(
        f"等待 {process.name} 就绪超时（{timeout}s）：{last}\n"
        f"--- {process.name} 日志 ---\n{process.logs()}"
    )


# ---------------------------------------------------------------- 数据库
def _db_now() -> str:
    """SQLite 里与 SQLAlchemy DateTime 兼容的时间字符串。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def insert_approved_task(
    db_path: Path,
    *,
    task_id: str,
    subtasks: list[dict[str, Any]],
    working_directory: str | None = None,
) -> str:
    """直接往库里插任务 + 子任务 + 合法审批记录，返回 plan_hash。

    为什么直接插：端到端测试要验证的是「HTTP → 调度 → 真 Agent」，
    不该再经过规划模型。审批记录与 tasks.plan_hash 用同一个指纹，
    满足 dispatcher.get_valid_approval() 的「decision=approve 且指纹一致」。
    任务停在 awaiting_approval，由测试调用真实的 POST /approve 推进。
    """
    now = _db_now()
    snapshot = {
        "mode": "agents",
        "subtasks": [
            {
                "id": str(spec["id"]),
                "title": str(spec["title"]),
                "description": str(spec.get("description") or spec["title"]),
                "capability": str(spec["capability"]),
                "depends_on": [str(dep) for dep in spec.get("depends_on") or []],
                "requires_approval": bool(spec.get("requires_approval", False)),
            }
            for spec in subtasks
        ],
    }
    plan_hash = hashlib.sha256(
        json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            "INSERT OR IGNORE INTO users (id, name, created_at) VALUES (?, ?, ?)",
            ("user_owner", "owner", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO conversations (id, user_id, title, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("conv_e2e", "user_owner", "B11 真实链路", now),
        )
        conn.execute(
            "INSERT INTO tasks ("
            "id, conversation_id, user_id, user_input, title, intent, status, "
            "risk_level, plan, plan_hash, device_id, working_directory, "
            "orchestrator_mode, aggregate, result_summary, report, error, "
            "created_at, updated_at, started_at, finished_at, idempotency_key"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                "conv_e2e",
                "user_owner",
                "完成一次跨 Agent 的真实链路验证",
                "B11 真实链路",
                "execute_task",
                "awaiting_approval",
                "low",
                json.dumps(snapshot, ensure_ascii=False),
                plan_hash,
                None,
                working_directory,
                "agents",
                None,
                None,
                "",
                "",
                now,
                now,
                None,
                None,
                None,
            ),
        )
        for seq, spec in enumerate(subtasks, start=1):
            conn.execute(
                "INSERT INTO subtasks ("
                "id, task_id, seq, title, description, capability, dependencies, "
                "requires_approval, approved_at, assigned_agent_id, status, result, "
                "error, created_at, updated_at, started_at, finished_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(spec["id"]),
                    task_id,
                    seq,
                    str(spec["title"]),
                    str(spec.get("description") or spec["title"]),
                    str(spec["capability"]),
                    json.dumps(
                        [str(dep) for dep in spec.get("depends_on") or []],
                        ensure_ascii=False,
                    ),
                    1 if spec.get("requires_approval") else 0,
                    None,
                    None,
                    "pending",
                    None,
                    None,
                    now,
                    now,
                    None,
                    None,
                ),
            )
        conn.execute(
            "INSERT INTO task_approvals ("
            "id, task_id, decision, decided_by, comment, plan_hash, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"appr_{task_id}",
                task_id,
                "approve",
                "user_owner",
                "直接插入的合法审批记录（指纹与 tasks.plan_hash 一致）",
                plan_hash,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return plan_hash
