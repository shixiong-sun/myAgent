# myAgent 连续开发进度（无人值守）

> 本文件是运行中断后恢复的唯一入口。每次改动后更新「下一步」。
> 分支：`feat/control-plane-unattended-20261209`　起始基线：`main@046bcf0`
> 门禁：`uv run pytest -q && uv run ruff check . && uv run mypy --strict src/`

## 基线审查（2026-12-09）

- 项目规模：约 100 个源文件、40+ 测试文件，FastAPI + LangGraph + SQLAlchemy。
- 原 B1–B6（契约 `docs/orchestrator/ARCHITECTURE.md`）全部已实现并有测试。
- 基线测试：`368 passed, 1 failed, 3 skipped`（32s）。
  - 唯一失败 `test_process_list_real`：`[Errno 1] Operation not permitted: 'ps'`，沙箱禁止进程列举，**环境问题**，非代码缺陷。
- REALCHAIN 五个缺陷真实状态：
  - B1 Planner 能力误判：**未修**（`planner.py` 只有 general_task→窄能力单向归一，缺反向 demote）。
  - B2 假成功：**已修**（HEAD `046bcf0`，`result_service.suspicious_output_reason`）。
  - A1 stderr 撑爆 meta：**未修**（`cli.py` stderr 全量进 meta）。
  - A2 Codex 多段截断：**未修**（`codex.py::_last_paragraph` 丢前半段）。
  - B3 Claude 全局配置污染：**未修**（无 `--model`、无配置隔离）。

## 八阶段总览

| 阶段 | 目标 | 状态 |
|---|---|---|
| 1 | 调度内核与任务可靠性 | 进行中 |
| 2 | Agent Runtime（Session / Workspace Manager） | 未开始 |
| 3 | 多设备执行环境管理 | 未开始 |
| 4 | 记忆系统 | 未开始 |
| 5 | 主动自动化与事件驱动 | 未开始 |
| 6 | 统一工具中心 | 未开始 |
| 7 | 统一交互控制中心 | 未开始 |
| 8 | 自我维护与自我迭代 | 未开始 |

## 阶段 1 · 调度内核

### 已完成
- [x] 全仓库审查 + 基线门禁 + 独立分支。

### 进行中 / 待办
- [ ] B1：Planner 反向 demote（窄能力无 hint 支撑 → general_task）+ 测试。
- [ ] A1：stderr 单独上限 + 尾部保留 + 截断元数据 + 测试。
- [ ] A2：Codex output 保留全文、末段进 meta.conclusion + 测试。
- [ ] B3：Claude 显式 `--model` + 隔离全局配置 + 模型回落明确报错 + 测试。
- [ ] 阶段 1 门禁全绿。

## 阶段 2–8
待阶段 1 收口后逐项展开，每项记录：完成功能 / 修改文件 / 测试结果 / 遗留 / 下一步。

## 恢复指引
1. `cd ~/myAgent && git branch --show-current` 确认在 `feat/control-plane-unattended-20261209`。
2. 跑门禁看当前红绿。
3. 从上表第一个未勾选的「待办」继续。
4. 若 `ps` 测试因沙箱失败，属环境限制，勿改测试断言。
