# FLAKY_DISPATCH_VALIDATION

- 验证时间：2026-12-22 23:23 CST
- 仓库：`shixiong-sun/myAgent`
- 目标分支：`fix/flaky-full-loop-dispatch-race`
- 基线：`2d0c7aab42a1e1bc30741e805804cea6fb52d23e`
- 当前 HEAD：`ec61e5dcee2f50917f7ee8575f628d0d911b4e72`
- 环境：macOS 14.8.9，uv 0.10.7
- 验证工作副本：`/Users/sunchangpeng/.hermes/cache/scratch/myAgent-val`（从本地仓库克隆后对齐到 `origin/fix/flaky-full-loop-dispatch-race`，未触碰主仓库 `~/myAgent` 的工作区改动）
- 证据目录：`/Users/sunchangpeng/.hermes/cache/scratch/myAgent-val-artifacts`

约束遵守情况：未修改生产代码、未修改测试断言、未修改超时、未增加 sleep、未修改 `main`、未合并任何分支。反向验证的临时回退未提交，结束后已恢复并与 HEAD 完全一致（`git diff --exit-code HEAD` 通过）。

---

## 第一部分：确认代码

### 1.1 当前分支与 HEAD

```text
$ git status --short --branch
## fix/flaky-full-loop-dispatch-race...origin/fix/flaky-full-loop-dispatch-race
$ git rev-parse HEAD
ec61e5dcee2f50917f7ee8575f628d0d911b4e72
$ git log --oneline --decorate -3
ec61e5d (HEAD -> fix/flaky-full-loop-dispatch-race, origin/fix/flaky-full-loop-dispatch-race) test(dispatcher): deterministically cover duplicate dispatch race
459e535 fix(dispatcher): preserve active result waiters on duplicate dispatch
2d0c7aa docs: record phase 3 slot-leak and double-failure validation
```

远程 `refs/heads/fix/flaky-full-loop-dispatch-race` 也是 `ec61e5dcee2f50917f7ee8575f628d0d911b4e72`。

### 1.2 两个提交的完整 diff（`2d0c7aa..HEAD`）

```diff
diff --git a/src/agent/services/dispatcher.py b/src/agent/services/dispatcher.py
index e518559..7bd318d 100644
--- a/src/agent/services/dispatcher.py
+++ b/src/agent/services/dispatcher.py
@@ -223,6 +223,7 @@ class TaskDispatcher:
             # ---- 2. 原子抢占（并发 + 重复下发都靠它挡）----
             # 只有「把 approved 条件更新成 running」成功的那一条路径能继续执行。
             # 同一任务的两个 dispatch 同时进来时，第二个 rowcount=0，直接退出。
+            claimed_dispatch = False
             try:
                 if task.status == TaskStatus.RUNNING.value:
                     logger.warning("任务 %s 已在运行，忽略重复下发", task_id)
@@ -233,6 +234,9 @@ class TaskDispatcher:
                 if not await service.claim_for_dispatch(task):
                     logger.warning("任务 %s 抢占失败（已被其它调度路径接管），本次不下发", task_id)
                     return
+                # 只有成功取得数据库调度权的调用方才拥有 task 级 registry 状态；
+                # 重复入口即使看到 RUNNING 并退出，也不能清理真正执行者的结果等待器。
+                claimed_dispatch = True
 
                 plan = ExecutionPlan.model_validate(task.plan)
                 # 用数据库里的步骤行（带 idempotency_key / 参数），而不是方案里的 PlanStep
@@ -295,7 +299,8 @@ class TaskDispatcher:
                 except Exception:  # noqa: BLE001 - 状态可能已迁移，忽略
                     logger.error("兜底标记失败，任务 %s 需人工检查", task_id)
             finally:
-                registry.clear_task(task_id)
+                if claimed_dispatch:
+                    registry.clear_task(task_id)
 
     async def _run_step(
         self,
diff --git a/tests/integration_tests/test_full_loop.py b/tests/integration_tests/test_full_loop.py
index 2c86dd6..359e24e 100644
--- a/tests/integration_tests/test_full_loop.py
+++ b/tests/integration_tests/test_full_loop.py
@@ -227,18 +227,46 @@ async def test_conversation_not_found(client: AsyncClient) -> None:
 
 
 async def test_auto_approved_task_dispatch_is_idempotent(
-    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
+    client: AsyncClient,
+    fake_llm: Any,
+    fake_device: FakeWebSocket,
+    monkeypatch: pytest.MonkeyPatch,
 ) -> None:
-    """API 已自动启动任务；重复触发旧调度入口不会重复执行。"""
+    """重复调度入口不得清理真正执行者持有的结果等待器。
+
+    人为固定竞态顺序：API 后台调度已下发第一步、并持有结果 Future；
+    此时再调用旧 dispatch 入口，确保重复调用在执行器返回结果前退出。
+    """
+    send_started = asyncio.Event()
+    allow_send = asyncio.Event()
+    original_send_json = fake_device.send_json
+
+    async def gated_send_json(data: dict[str, Any]) -> None:
+        if data.get("type") == "task.execute":
+            send_started.set()
+            await allow_send.wait()
+        await original_send_json(data)
+
+    monkeypatch.setattr(fake_device, "send_json", gated_send_json)
+
     response = await client.post("/api/chat", json={"message": "检查系统状态"})
     task_id = response.json()["task_id"]
 
     from agent.services.dispatcher import dispatcher
 
-    await dispatcher.dispatch(task_id)
+    try:
+        # 等到后台调度已注册 Future 并进入 WebSocket 发送阶段。
+        await asyncio.wait_for(send_started.wait(), timeout=5.0)
+        # 此调用应识别 RUNNING 并退出，不能清除后台执行者的 Future。
+        await dispatcher.dispatch(task_id)
+    finally:
+        # 无论重复入口是否抛错，都放行真实执行链，避免测试遗留后台任务。
+        allow_send.set()
 
-    detail = await client.get(f"/api/tasks/{task_id}")
-    assert detail.json()["status"] in {"running", "verifying", "succeeded"}
     final = await _wait_terminal(client, task_id)
-    assert final["status"] == "succeeded"
-    assert fake_device.sent
+    assert final["status"] == "succeeded", final
+    execute_messages = [
+        message for message in fake_device.sent
+        if message.get("type") == "task.execute"
+    ]
+    assert len(execute_messages) == 2, "两个步骤各执行一次，不得重复下发"
```

### 1.3 main 未修改、无合并提交

```text
本地 main / origin/main: dce76297ec15a963e943ee26598eb7d37e8e90ed
远程 refs/heads/main:    dce76297ec15a963e943ee26598eb7d37e8e90ed
$ git log --merges --oneline 2d0c7aa..HEAD
（空）
```

两个提交父链为线性：

- `459e535` 的父提交：`2d0c7aab42a1e1bc30741e805804cea6fb52d23e`
- `ec61e5d` 的父提交：`459e535f9eb843666c9e246ca679794a8fb3890a`

### 1.4 `claimed_dispatch` 只在 `claim_for_dispatch()` 成功后置 True

`src/agent/services/dispatcher.py`（HEAD）第 226–239 行：

- 第 226 行：`claimed_dispatch = False`
- 第 228–230 行：任务已是 `RUNNING` 时直接 `return`，此时 `claimed_dispatch` 仍为 `False`
- 第 231–233 行：非 `APPROVED` 状态直接 `return`，仍为 `False`
- 第 234–236 行：`claim_for_dispatch(task)` 返回 `False` 时直接 `return`，仍为 `False`
- 第 239 行：仅当 `claim_for_dispatch` 返回 `True` 后才设置 `claimed_dispatch = True`

### 1.5 重复调度入口退出时不会清理真正执行者的 registry 状态

`src/agent/services/dispatcher.py`（HEAD）第 301–303 行：

```python
finally:
    if claimed_dispatch:
        registry.clear_task(task_id)
```

重复入口（任务已 `RUNNING`）在 `claimed_dispatch` 仍为 `False` 时从 `try` 中 `return`，`finally` 会执行但不会调用 `registry.clear_task(task_id)`，因此不会取消/删除真正执行者通过 `registry.expect_result()` 注册的 Future。

基线版本（`2d0c7aa`）对应位置是无条件 `registry.clear_task(task_id)`；这正是反向验证中复现的故障点。`claim_for_dispatch()` 成功后的异常/取消路径仍会在 `finally` 中清理自己拥有的 registry 状态。

---

## 第二部分：反向验证

步骤：

1. 测试文件保持分支新版本 `tests/integration_tests/test_full_loop.py`（`ec61e5d`）。
2. 临时执行 `git checkout 2d0c7aab42a1e1bc30741e805804cea6fb52d23e -- src/agent/services/dispatcher.py`，将生产 `dispatcher.py` 恢复为基线版本。
3. 连续执行 5 次（每次独立 pytest 进程）：

```bash
uv run pytest tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent -q -p no:cacheprovider
```

4. 恢复：`git checkout HEAD -- src/agent/services/dispatcher.py`，未提交任何临时回退，恢复后 `git diff --exit-code HEAD` 为空。

### 反向验证结果（基线 dispatcher + 新测试）

| 次数 | 退出码 | 耗时(s) | 结果 | 完整日志 |
|---:|---:|---:|---|---|
| 1 | 1 | 17.872 | Failed | `reverse/run1.log` |
| 2 | 1 | 17.574 | Failed | `reverse/run2.log` |
| 3 | 1 | 17.973 | Failed | `reverse/run3.log` |
| 4 | 1 | 19.164 | Failed | `reverse/run4.log` |
| 5 | 1 | 17.571 | Failed | `reverse/run5.log` |

5/5 稳定失败，退出码均为 1。每次耗时约 17.5–19.2s（等待 `_wait_terminal` 的 15s 超时）。

### 反向验证完整失败日志（第 1 次，`reverse/run1.log`）

```text
$ uv run pytest tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent -q -p no:cacheprovider
exit_code=1
elapsed_seconds=17.872
--- STDOUT ---
F                                                                        [100%]
=================================== FAILURES ===================================
________________ test_auto_approved_task_dispatch_is_idempotent ________________

client = <httpx.AsyncClient object at 0x112ebc440>
fake_llm = <tests.conftest.FakeLLM object at 0x112ebcfe0>
fake_device = <tests.conftest.FakeWebSocket object at 0x112b1b980>
monkeypatch = <_pytest.monkeypatch.MonkeyPatch object at 0x106670f50>

    async def test_auto_approved_task_dispatch_is_idempotent(
        client: AsyncClient,
        fake_llm: Any,
        fake_device: FakeWebSocket,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """重复调度入口不得清理真正执行者持有的结果等待器。
    
        人为固定竞态顺序：API 后台调度已下发第一步、并持有结果 Future；
        此时再调用旧 dispatch 入口，确保重复调用在执行器返回结果前退出。
        """
        send_started = asyncio.Event()
        allow_send = asyncio.Event()
        original_send_json = fake_device.send_json
    
        async def gated_send_json(data: dict[str, Any]) -> None:
            if data.get("type") == "task.execute":
                send_started.set()
                await allow_send.wait()
            await original_send_json(data)
    
        monkeypatch.setattr(fake_device, "send_json", gated_send_json)
    
        response = await client.post("/api/chat", json={"message": "检查系统状态"})
        task_id = response.json()["task_id"]
    
        from agent.services.dispatcher import dispatcher
    
        try:
            # 等到后台调度已注册 Future 并进入 WebSocket 发送阶段。
            await asyncio.wait_for(send_started.wait(), timeout=5.0)
            # 此调用应识别 RUNNING 并退出，不能清除后台执行者的 Future。
            await dispatcher.dispatch(task_id)
        finally:
            # 无论重复入口是否抛错，都放行真实执行链，避免测试遗留后台任务。
            allow_send.set()
    
>       final = await _wait_terminal(client, task_id)
                ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

tests/integration_tests/test_full_loop.py:266: 
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ 

client = <httpx.AsyncClient object at 0x112ebc440>
task_id = 'task_a6a551f206474c8d', timeout = 15.0

    async def _wait_terminal(client: AsyncClient, task_id: str, timeout: float = 15.0) -> dict[str, Any]:
        """轮询到任务进入终态。"""
        deadline = asyncio.get_running_loop().time() + timeout
        last: dict[str, Any] = {}
        while asyncio.get_running_loop().time() < deadline:
            response = await client.get(f"/api/tasks/{task_id}")
            assert response.status_code == 200
            last = response.json()
            if last.get("status") in TERMINAL:
                return last
            await asyncio.sleep(0.05)
>       raise AssertionError(f"任务 {task_id} 在 {timeout}s 内没有进入终态，最后状态：{last.get('status')}")
E       AssertionError: 任务 task_a6a551f206474c8d 在 15.0s 内没有进入终态，最后状态：running

tests/integration_tests/test_full_loop.py:93: AssertionError
------------------------------ Captured log call -------------------------------
WARNING  agent.services.dispatcher:dispatcher.py:228 任务 task_a6a551f206474c8d 已在运行，忽略重复下发
WARNING  agent.services.registry:registry.py:183 收到无人等待的结果：task_a6a551f206474c8d:1（可能已超时）
=========================== short test summary info ============================
FAILED tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent
1 failed in 16.35s

--- STDERR ---
```

失败机理：重复 `dispatcher.dispatch()` 在任务 `RUNNING` 时退出，但旧代码的 `finally` 无条件 `registry.clear_task(task_id)`，把后台真正执行者等待的 `task:1` Future 取消/删除；随后假执行器返回结果时 registry 日志出现 `收到无人等待的结果：task_...:1`，真实调度永远等不到结果，任务停留在 `running`，15s 后 `_wait_terminal` 抛 `AssertionError`。

### 修复版本同一测试

```bash
uv run pytest tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent -q -p no:cacheprovider
```

结果：`1 passed`，退出码 0，耗时 2.841s（日志 `reverse/fixed_once.log`）。后续 50 次压力测试也全部通过。

---

## 第三部分：连续 50 次压力测试

命令（每次独立启动 pytest 进程，每次保存完整日志）：

```bash
uv run pytest tests/integration_tests/test_full_loop.py::test_auto_approved_task_dispatch_is_idempotent -q -p no:cacheprovider
```

说明：为避免 `uv run` 自动改写与本分支无关的 `uv.lock` 元数据，运行子进程时附加了 `UV_FROZEN=1`；实际执行的 pytest 命令与超时/断言完全不变，未增加 sleep、未延长超时、未修改断言。

### 汇总

- 总轮次：50
- Passed：50
- Failed：0
- 耗时：最小 2.054s，最大 4.363s，平均 2.297s，总计 114.83s

### 50 次逐次结果

| 轮次 | 退出码 | 耗时(s) | 结果 | 日志 |
|---:|---:|---:|---|---|
| 1 | 0 | 2.932 | Passed | `stress/run01.log` |
| 2 | 0 | 3.007 | Passed | `stress/run02.log` |
| 3 | 0 | 4.363 | Passed | `stress/run03.log` |
| 4 | 0 | 2.210 | Passed | `stress/run04.log` |
| 5 | 0 | 2.322 | Passed | `stress/run05.log` |
| 6 | 0 | 2.254 | Passed | `stress/run06.log` |
| 7 | 0 | 2.312 | Passed | `stress/run07.log` |
| 8 | 0 | 2.544 | Passed | `stress/run08.log` |
| 9 | 0 | 2.149 | Passed | `stress/run09.log` |
| 10 | 0 | 2.070 | Passed | `stress/run10.log` |
| 11 | 0 | 2.264 | Passed | `stress/run11.log` |
| 12 | 0 | 2.162 | Passed | `stress/run12.log` |
| 13 | 0 | 2.224 | Passed | `stress/run13.log` |
| 14 | 0 | 2.412 | Passed | `stress/run14.log` |
| 15 | 0 | 2.637 | Passed | `stress/run15.log` |
| 16 | 0 | 2.060 | Passed | `stress/run16.log` |
| 17 | 0 | 2.309 | Passed | `stress/run17.log` |
| 18 | 0 | 2.212 | Passed | `stress/run18.log` |
| 19 | 0 | 2.111 | Passed | `stress/run19.log` |
| 20 | 0 | 2.435 | Passed | `stress/run20.log` |
| 21 | 0 | 2.207 | Passed | `stress/run21.log` |
| 22 | 0 | 2.076 | Passed | `stress/run22.log` |
| 23 | 0 | 2.310 | Passed | `stress/run23.log` |
| 24 | 0 | 2.198 | Passed | `stress/run24.log` |
| 25 | 0 | 2.101 | Passed | `stress/run25.log` |
| 26 | 0 | 2.423 | Passed | `stress/run26.log` |
| 27 | 0 | 2.173 | Passed | `stress/run27.log` |
| 28 | 0 | 2.096 | Passed | `stress/run28.log` |
| 29 | 0 | 2.054 | Passed | `stress/run29.log` |
| 30 | 0 | 2.418 | Passed | `stress/run30.log` |
| 31 | 0 | 2.064 | Passed | `stress/run31.log` |
| 32 | 0 | 2.096 | Passed | `stress/run32.log` |
| 33 | 0 | 2.337 | Passed | `stress/run33.log` |
| 34 | 0 | 2.120 | Passed | `stress/run34.log` |
| 35 | 0 | 2.095 | Passed | `stress/run35.log` |
| 36 | 0 | 2.293 | Passed | `stress/run36.log` |
| 37 | 0 | 2.078 | Passed | `stress/run37.log` |
| 38 | 0 | 2.070 | Passed | `stress/run38.log` |
| 39 | 0 | 2.416 | Passed | `stress/run39.log` |
| 40 | 0 | 2.329 | Passed | `stress/run40.log` |
| 41 | 0 | 2.082 | Passed | `stress/run41.log` |
| 42 | 0 | 2.254 | Passed | `stress/run42.log` |
| 43 | 0 | 2.148 | Passed | `stress/run43.log` |
| 44 | 0 | 2.105 | Passed | `stress/run44.log` |
| 45 | 0 | 2.171 | Passed | `stress/run45.log` |
| 46 | 0 | 2.252 | Passed | `stress/run46.log` |
| 47 | 0 | 2.197 | Passed | `stress/run47.log` |
| 48 | 0 | 2.122 | Passed | `stress/run48.log` |
| 49 | 0 | 2.493 | Passed | `stress/run49.log` |
| 50 | 0 | 2.059 | Passed | `stress/run50.log` |

50 次均未出现失败轮次，因此压力测试阶段无失败日志可粘贴；每次完整 stdout/stderr 日志保存在 `/Users/sunchangpeng/.hermes/cache/scratch/myAgent-val-artifacts/stress/run01.log` 至 `run50.log`。

---

## 第四部分：回归检查

| 命令 | 退出码 | Passed | Failed | Skipped | Not Run | 耗时(s) | 说明 |
|---|---:|---:|---:|---:|---:|---:|---|
| `uv run pytest tests/integration_tests/test_full_loop.py -q` | 0 | 10 | 0 | 0 | 0 | 3.142 | `10 passed in 1.91s` |
| `uv run pytest tests -q` | 0 | 655 | 0 | 3 | 0 | 94.394 | `655 passed, 3 skipped in 90.98s` |
| `uv run ruff check .` | 0 | — | — | — | — | 0.136 | `All checks passed!` |
| `uv run mypy --strict src/` | 0 | — | — | — | — | 20.014 | `Success: no issues found in 111 source files` |
| `uv run codespell --ignore-words=.codespellignore README.md src/` | 0 | — | — | — | — | 0.247 | 首次退出码 2、`Failed to spawn: codespell`（项目 dev 依赖未安装 codespell，Not Run）；执行 `uv pip install codespell` 安装 2.4.3 后按原命令复跑通过，无输出 |

完整日志位于 `/Users/sunchangpeng/.hermes/cache/scratch/myAgent-val-artifacts/regression/`：
`full_loop_tests.log`、`all_tests.log`、`ruff.log`、`mypy.log`、`codespell.log`。

备注：`ruff check .` 首次运行时，验证辅助脚本临时放在仓库内被 `T201 print found` 检出（退出码 1）；已将验证辅助产物移出仓库后，在干净工作副本上按原命令复跑通过。该临时文件从未进入分支代码或提交。

---

## 第五部分：并发正确性检查

补充只读验证脚本位于仓库外：`/Users/sunchangpeng/.hermes/cache/scratch/myAgent-val-artifacts/test_registry_poststate.py`。它复用仓库测试夹具但不修改仓库代码/断言，命令：

```bash
uv run pytest /Users/sunchangpeng/.hermes/cache/scratch/myAgent-val-artifacts/test_registry_poststate.py -q -p tests.conftest -p tests.integration_tests.test_full_loop -p anyio -p no:cacheprovider
```

结果：`2 passed in 1.41s`，退出码 0（日志 `regression/poststate.log`）。

| # | 检查项 | 结论 | 证据 |
|---:|---|---|---|
| 1 | 重复调度入口不能清除其他执行者的 Future | **Passed** | 代码第 301–303 行有 `if claimed_dispatch` 保护；反向验证（基线代码 + 新测试）5/5 失败；修复版 50/50 通过 |
| 2 | 真正的执行者仍能收到执行器返回的结果 | **Passed** | 压力测试 50/50 到达 `succeeded`；反向验证任务卡在 `running`；日志无“无人等待的结果” |
| 3 | 两个步骤各自只执行一次 | **Passed** | 新测试断言 `len(execute_messages) == 2` 在 50/50 通过；补充验证记录 2 个 `TaskStep` 且均为 `done`、2 条 `task.execute` |
| 4 | 不产生重复 AgentRun 或重复下发 | **Passed** | 补充验证查询该任务 `AgentRun` 数量为 0（经典 local 链路不创建 AgentRun），`TaskStep` 数量为 2，`task.execute` 数量为 2；`claim_for_dispatch` 数据库条件更新保证只有一个调度者继续 |
| 5 | 正常执行完成后 registry 状态正常清理 | **Passed** | 补充验证正常完成后 `registry._futures` 中该任务前缀残留为 `[]`；`resolve_result` 弹出等待器，`finally` 兜底 `clear_task` |
| 6 | 失败或异常退出路径仍能正确清理自己拥有的资源 | **Passed** | 补充验证在已抢到调度权后注入 `_attempt_step` 异常（先注册一个等待 Future 再抛错）：任务状态为 `failed`，该 Future 已 cancelled/done，registry 残留为 `[]`；`finally` 在异常/取消时都会执行；抢占前退出的入口本身没有登记 registry 资源 |

---

## 观察与未修复项（仅证据，不自行修改）

1. `codespell` 不在项目 dev 依赖中，按原命令首次无法启动（`error: Failed to spawn: codespell`，退出码 2）；安装 `codespell==2.4.3` 后检查通过。这是环境/依赖声明缺口，非本分支引入。
2. 在干净工作副本运行 `uv run` 会自动重写 `uv.lock`（差异来自 `pyproject.toml` 已有 `observability` extra 与 lock 元数据不同步）；本次使用 `UV_FROZEN=1` 避免污染分支，`git status` 最终干净。
3. 单测隔离运行时 stderr 反复出现 `Loop <_UnixSelectorEventLoop ...> closed`（50/50 轮次及单文件回归均可见），退出码仍为 0，属于既有事件循环收尾提示，不影响测试结果；未修改。

## 最终结论

**PASS / 验证通过。**

- 分支与 HEAD 已确认：`fix/flaky-full-loop-dispatch-race` @ `ec61e5dcee2f50917f7ee8575f628d0d911b4e72`，基线 `2d0c7aab42a1e1bc30741e805804cea6fb52d23e`，两个提交 diff 仅涉及 `dispatcher.py` 与 `test_full_loop.py`，无合并、main 未变。
- 反向验证：新测试在基线 dispatcher 上 5/5 稳定失败，证明测试确实捕获该竞态。
- 修复验证：新测试 50/50 通过，无失败、无跳过。
- 回归：`tests/integration_tests/test_full_loop.py` 10 passed；全量 `tests` 655 passed / 3 skipped；`ruff`、`mypy --strict`、`codespell` 均通过。
- 并发正确性六项均有代码与运行证据支持；未发现新的功能性缺陷。所有验证均未修改生产代码、测试断言、超时或增加 sleep。
