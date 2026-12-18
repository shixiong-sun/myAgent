# 部署（生产环境）

两种走法，按你手上有什么选：

| 方式 | 适合 | 依赖 |
|---|---|---|
| Docker Compose | 有 Docker 的 Linux 服务器 | docker + compose 插件 |
| systemd + uv | 没有 Docker（例如很干净的 Debian/Ubuntu） | python3.12 + uv |

两条路由都必须遵守同一条铁律：**云端只监听 127.0.0.1，公网只开 nginx 的 443**。

---

## 一、准备配置

```bash
cp .env.example .env
```

必须改的值（其余保持默认即可）：

```ini
APP_ENV=production                      # 打开生产硬校验（下面几条不满足会拒绝启动）
DEEPSEEK_API_KEY=sk-真实key
API_TOKEN=$(openssl rand -hex 24)      # CLI / 手机端令牌，≥16 位
DEVICE_TOKEN=$(openssl rand -hex 24)   # 执行器注册令牌，≥16 位，不能与 API_TOKEN 相同
HOST=127.0.0.1                          # 只对本机开放
```

`APP_ENV=production` 时，启动会检查：`API_TOKEN` / `DEVICE_TOKEN` 非空且 ≥16 位、互不相同、不是开发默认值；
`DISPATCH_ADMIN_TOKEN` 如配置则必须 ≥32 位且与 `API_TOKEN` 不同；`API_REPLICA_COUNT=1`；
`NOTIFY_CHANNEL` 不能是 `macos`（云端没有通知栏）。
任何一条不满足 → 进程直接退出并在日志里列出原因，配置漏项不会变成"看起来正常但在裸奔"。

可选但推荐：

```ini
NOTIFY_CHANNEL=webhook                 # 远程机器没有通知栏
NOTIFY_WEBHOOK_URL=https://api.telegram.org/bot<token>/sendMessage
NOTIFY_WEBHOOK_EXTRA={"chat_id": "123456789"}
```

---

## 二、方式 A：Docker Compose

```bash
docker compose up -d --build
docker compose logs -f api                       # 启动时自动执行 Alembic upgrade head
```

用 PostgreSQL（更稳，推荐给长期运行）：

```bash
echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)" >> .env
# 把 .env 里的 DATABASE_URL 改成：
#   DATABASE_URL=postgresql+asyncpg://xiaoxiao:<同一个密码>@db:5432/xiaoxiao
docker compose --profile postgres up -d --build
# 启动日志出现「Alembic 数据库迁移已完成」后再接入流量
```

升级流程（改完代码）：

```bash
git pull && docker compose up -d --build
```

回滚：

```bash
# 先恢复数据库备份，再部署上一个镜像 tag；不要单独 downgrade 后继续启动新版本
```

---

## 三、方式 B：systemd + uv（没有 Docker）

```bash
# 1. 建用户与目录
sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao
sudo -u xiaoxiao git clone git@github.com:shixiong-sun/myAgent.git /home/xiaoxiao/myAgent

# 2. 装依赖（uv 会按 uv.lock 精确安装）
curl -LsSf https://astral.sh/uv/install.sh | sudo -u xiaoxiao sh
cd /home/xiaoxiao/myAgent && sudo -u xiaoxiao /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev

# 3. 配置
sudo -u xiaoxiao cp .env.example .env && sudo -u xiaoxiao nano .env

# 4. 交给 systemd（服务启动时自动执行 Alembic upgrade head）
sudo cp deploy/xiaoxiao.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now xiaoxiao
journalctl -u xiaoxiao -f
```

---

## 四、nginx（HTTPS + WSS）

```bash
sudo cp deploy/nginx-xiaoxiao.conf /etc/nginx/conf.d/
sudo sed -i 's/xiaoxiao.example.com/你的域名/g' /etc/nginx/conf.d/nginx-xiaoxiao.conf
sudo certbot certonly --nginx -d 你的域名
sudo nginx -t && sudo systemctl reload nginx
```

验证 WebSocket 真的通了（不是只看 HTTP）：

```bash
# 从本地 Mac 指向公网域名，看执行器能否注册
EXECUTOR_URL=wss://你的域名/ws/executor DEVICE_TOKEN=<DEVICE_TOKEN> xiaoxiao-executor
# 另一个终端：
curl -s https://你的域名/health -H "X-API-Token: <API_TOKEN>"
# 期望：{"ok":true,"devices_online":1,...}
```

---

## 五、上线检查清单

- [ ] `curl http://服务器IP:8765` **不通**（端口只绑 127.0.0.1 / 防火墙拦住）
- [ ] `https://域名/health` 返回 `devices_online >= 1`
- [ ] `API_TOKEN` / `DEVICE_TOKEN` 都是 32 位以上随机串，不是 `scp_jarvis`
- [ ] `data/` 有备份（`tar czf` 定时任务或云盘快照）
- [ ] `journalctl -u xiaoxiao` 或 `docker compose logs` 里没有反复重启
- [ ] 杀掉执行器进程，云端在 15 秒内把设备标离线（`/api/devices` 的 online=false）
- [ ] 重启云端后 `xiaoxiao tasks` 里没有卡在 `running` 的历史任务（启动对账已生效）

---

## 六、已知限制（别当成 bug）

- **执行器必须在 Mac 上跑**：云端只做规划与授权，动手是本地的事。服务器上跑执行器没有意义。
- **当前只支持单副本**：生产环境设置 `API_REPLICA_COUNT=1`，并保持一个 Uvicorn worker。
  执行器 WebSocket 连接表是进程内存；`InstanceLock` 只选主，不提供跨实例消息路由。
  PostgreSQL 可以提升数据库并发与可靠性，但不代表当前版本已经支持 API 水平扩容。
- **下发幂等**：同一任务的下发靠数据库条件更新抢占（`claim_for_dispatch`），
  可以防止重复 claim；但这不能替代 WebSocket 跨实例路由。
  验证：`uv run python scripts/stress_claim.py -w 20 -r 10`（单实例 SQLite 或 PG）。
- **checkpointer**：默认 SQLite 文件 `data/langgraph_checkpoints.db`；用 PostgreSQL 时
  需要额外装 `uv sync --extra postgres`（LangGraph 状态写进同一个 PG 库）。
- SQLite 适合单机自用；PostgreSQL 适合更高并发和更可靠持久化，但当前 API 仍必须单副本。
