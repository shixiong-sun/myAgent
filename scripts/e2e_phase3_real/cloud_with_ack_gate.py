"""带 ACK 闸门的测试云端启动器（仅在隔离测试环境使用，不改 src/）。

用途：在「Receipt 已提交、ACK 尚未发送」的精确窗口做可控故障注入。

    P3_ACK_GATE=hold        拦截第一条 ACK 并永久阻塞（供外部在确认 Receipt 已提交后 kill -9）
    P3_ACK_GATE=delay:<秒>  只对每个 result_id 的首次 ACK 延迟 N 秒（拉宽窗口，不影响重传 ACK）
    P3_ACK_GATE=none        不拦截（等价于普通云端）

每次拦截都会在 P3_GATE_DIR 写一个 ack_intercept_<result_id>.json 标记（含时间戳与模式），
作为「ACK 未发出」的证据；真正的 `_send_result_ack` 在拦截放行后才调用。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import uvicorn

MODE = os.environ.get("P3_ACK_GATE", "none")
GATE_DIR = Path(os.environ.get("P3_GATE_DIR", "/tmp/p3-gate"))
_seen: set[str] = set()


def install_gate() -> None:
    """把 ws 模块的 _send_result_ack 换成带闸门的实现。"""
    from agent.api.routes import ws as ws_module

    original = ws_module._send_result_ack

    async def gated(device_id: str, result_id: str, run_id: str, task_id: str) -> None:
        mode = MODE
        first = result_id not in _seen
        if first and mode != "none":
            _seen.add(result_id)
            GATE_DIR.mkdir(parents=True, exist_ok=True)
            marker = {
                "result_id": result_id,
                "run_id": run_id,
                "task_id": task_id,
                "device_id": device_id,
                "mode": mode,
                "pid": os.getpid(),
                "intercepted_at": time.time(),
                "intercepted_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
            }
            (GATE_DIR / f"ack_intercept_{result_id}.json").write_text(
                json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (GATE_DIR / "ack_intercept.log").open("a", encoding="utf-8").write(
                json.dumps(marker, ensure_ascii=False) + "\n"
            )
            print(f"[ACK-GATE] 拦截 ACK：result={result_id} mode={mode}", flush=True)
            if mode == "hold":
                # 永不返回：ACK 不会发出，接线保持挂着等外部 kill -9
                await asyncio.Event().wait()
                return
            if mode.startswith("delay:"):
                seconds = float(mode.split(":", 1)[1])
                print(f"[ACK-GATE] 延迟 {seconds}s 后发送 ACK：result={result_id}", flush=True)
                await asyncio.sleep(seconds)
        await original(device_id, result_id, run_id, task_id)

    ws_module._send_result_ack = gated  # type: ignore[assignment]
    print(f"[ACK-GATE] 已安装闸门 mode={MODE} dir={GATE_DIR}", flush=True)


def main() -> None:
    """安装闸门后启动 uvicorn（与普通云端同样的端口/库）。"""
    install_gate()
    from agent.api.main import app

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8899")), log_level="info")


if __name__ == "__main__":
    main()
