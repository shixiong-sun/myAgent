"""执行器命令行入口：`uv run xiaoxiao-executor` 或 `python -m agent.executor`。

用法：
    uv run xiaoxiao-executor                    # 用 .env 里的地址和令牌
    uv run xiaoxiao-executor --url ws://1.2.3.4:8765/ws/executor
    uv run xiaoxiao-executor --list             # 只打印本机能力清单，不连接
"""

from __future__ import annotations

import argparse
import asyncio

from agent.core.logging import setup_logging
from agent.executor.capabilities import capability_infos
from agent.executor.client import ExecutorClient


def main() -> None:
    """解析参数并启动执行器。"""
    parser = argparse.ArgumentParser(description="小小 本地执行器")
    parser.add_argument("--url", default=None, help="云端 WebSocket 地址")
    parser.add_argument("--token", default=None, help="设备令牌（默认读 .env 的 DEVICE_TOKEN）")
    parser.add_argument("--device-id", default=None, help="设备 ID（默认 mac_<主机名>）")
    parser.add_argument("--name", default="mac", help="设备显示名")
    parser.add_argument("--list", action="store_true", help="只列出本机能力，不连接云端")
    args = parser.parse_args()

    setup_logging("INFO")

    if args.list:
        for cap in capability_infos():
            print(f"- {cap['name']}: {cap['description']}（风险 {cap['risk_level']}）")
        return

    client = ExecutorClient(
        url=args.url, token=args.token, device_id=args.device_id, name=args.name
    )
    print(f"执行器启动：{client.device_id} → {client.url}（Ctrl+C 停止）")
    try:
        asyncio.run(client.run_forever())
    except KeyboardInterrupt:
        print("\n执行器已停止")


if __name__ == "__main__":
    main()
