# myAgent（小小）项目约定

中文注释与中文文档字符串是项目风格，新代码保持一致。命名、日志、错误信息一律中文。

## 定位（2026-12 起）

myAgent = **多 Agent 调度中心**，不亲自执行专业任务。详见 `docs/orchestrator/ARCHITECTURE.md`（契约）
与 `docs/orchestrator/PHASES.md`（分批实施清单）。改架构相关代码前必须读这两份。

三个概念不许混用：Task（用户目标）/ Subtask（工作单元，带依赖）/ AgentRun（Agent 的一次运行）。

## 改代码的硬约束

1. **不许删旧链路**：`executor/` + `task_steps` + `services/dispatcher.dispatch_task()` 是
   `ORCHESTRATOR_MODE=local` 的兼容路径，一行都不能坏。新逻辑走 `agents` 模式。
2. **状态只走状态机**：`schemas/enums.py` 的 `ALLOWED_TRANSITIONS` / `ensure_transition()` /
   子任务状态机函数。不许在 service 里直接赋 `status=...` 绕过校验。
3. **新增子包必须登记** `pyproject.toml` 的 `[tool.setuptools] packages`（显式列表，漏一个就
   `ModuleNotFoundError`），改完 `uv sync`。
4. **数据库改动一律 Alembic 手写迁移**（`migrations/versions/`），禁止 create_all 建新表。
   新增 NOT NULL 列必须给 `server_default`，老库里已有数据。
5. **ORM 关系别懒加载**：新建对象访问 `task.steps` 之类会 `MissingGreenlet`，显式 `select()` 查询。
6. **子进程一律 `asyncio.create_subprocess_exec`**，不许 `shell=True`、不许拼 shell 字符串。
7. **httpx 客户端**：本机/内网请求要 `trust_env=False`（系统代理会劫走 127.0.0.1）。

## 门禁（每次提交前全绿）

```bash
cd ~/myAgent
uv run pytest -q
uv run ruff check .        # 必须是 .，CI 覆盖 migrations/
uv run mypy --strict src/  # 0 error
```
codespell 拼写误报写进 `.codespellignore`（如 `selectin`）。
macOS 没有 `timeout` 命令；bash 里变量用 `${VAR}`（全角逗号会被当变量名一部分）。

## 常用命令

```bash
xiaoxiao            # 后台起云端 + 执行器 + 进会话
xiaoxiao serve      # FastAPI 127.0.0.1:8765
xiaoxiao-executor   # 本地执行器
xiaoxiao chat       # 交互会话
```
测试用 `tests/conftest.py` 的 `FakeLLM`（按系统提示词分流）和 `FakeWebSocket`，不打真 API。

## 测试写法

- pytest + `pytest-asyncio`（`asyncio_mode=auto`），DB 用临时 SQLite。
- 新功能必须有覆盖真实路径的测试，不许「只测私有函数」。
- 不要为了通过测试去改断言/删用例；如需改接口，说明理由并同步更新所有调用点。
