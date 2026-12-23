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
# 把路径改成实际仓库目录；后续命令均使用该绝对路径。
PROJECT_DIR=/home/xiaoxiao/myAgent
cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"
```

必须改的值（其余保持默认即可）：

```ini
APP_ENV=production                      # 打开生产硬校验（下面几条不满足会拒绝启动）
DEEPSEEK_API_KEY=sk-真实key
API_TOKEN=$(openssl rand -hex 24)      # CLI / 手机端令牌，≥16 位
DEVICE_TOKEN=$(openssl rand -hex 24)   # 执行器注册令牌，≥16 位，不能与 API_TOKEN 相同
HOST=127.0.0.1                          # 只对本机开放
```

`APP_ENV=production` 时，启动会检查：两个令牌非空且 ≥16 位、互不相同、不是 `scp_jarvis`
这类开发默认值、`NOTIFY_CHANNEL` 不是 `macos`（云端没有通知栏）。
任何一条不满足 → 进程直接退出并在日志里列出原因，配置漏项不会变成"看起来正常但在裸奔"。

可选但推荐：

```ini
NOTIFY_CHANNEL=webhook                 # 远程机器没有通知栏
NOTIFY_WEBHOOK_URL=https://api.telegram.org/bot<token>/sendMessage
NOTIFY_WEBHOOK_EXTRA={"chat_id": "123456789"}
```

---

## 二、方式 A：Docker Compose

镜像以非 root 用户 `uid=10001` 运行，宿主机挂载的 `./data` 必须提前创建并赋予该 UID 写权限。**首次部署和新建数据目录时先执行：**

```bash
mkdir -p data
sudo chown 10001:10001 data
sudo chmod 750 data
```

如果 `data/` 已经包含旧数据，先备份；确认容器仍以 UID 10001 运行后，再检查目录及其已有文件的属主/权限，不能只修目录本身却让已有文件仍不可写。使用 rootless Docker 时，需按实际 user-namespace UID 映射设置宿主机属主，不能盲目照搬 10001。

```bash
docker compose build api
docker compose run --rm --no-deps api alembic upgrade head  # 必须先迁移
docker compose up -d api
docker compose logs -f api                       # 看启动日志
```

用 PostgreSQL（更稳，推荐给长期运行）：

```bash
echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)" >> .env
# 把 .env 里的 DATABASE_URL 改成：
#   DATABASE_URL=postgresql+asyncpg://xiaoxiao:<同一个密码>@db:5432/xiaoxiao
docker compose --profile postgres up -d db
docker compose build api
docker compose run --rm --no-deps api alembic upgrade head
docker compose up -d api
```

升级流程（改完代码）：

1. 先通过云厂商快照或 `pg_dump` 做数据库备份，并确认备份可恢复。
2. 停止 API，避免应用启动时的 `create_all` 与 Alembic 同时改表。
3. 构建新镜像，使用一次性容器执行迁移。
4. 迁移成功后再启动 API；迁移失败就保持 API 停止，先排查，不要让旧代码/新结构混跑。

```bash
docker compose stop api
git pull
docker compose build api
docker compose run --rm --no-deps api alembic upgrade head
docker compose up -d api
```

回滚原则：

- **不要把 `alembic downgrade -1` 当成通用回滚按钮**：迁移可能删除新表及其中的数据（例如 RetryIntent）。
- 对纯新增且向后兼容的迁移，通常只回滚应用镜像，数据库保留在新版本结构。
- 如果迁移本身不可向后兼容，先停止服务，再按预先演练过的方案恢复迁移前数据库备份，并部署匹配的旧镜像；不要临时猜测 downgrade 命令。

```bash
# 将已经存在的旧镜像重新标记为 compose 使用的固定镜像名，再启动服务
docker tag xiaoxiao-cloud:<上一个版本tag> xiaoxiao-cloud:1.0.0
docker compose up -d api
```

---

## 三、方式 B：systemd + uv（没有 Docker）

```bash
# 1. 建用户、代码目录与可写数据目录
sudo useradd --system --create-home --shell /usr/sbin/nologin xiaoxiao
sudo -u xiaoxiao git clone git@github.com:shixiong-sun/myAgent.git /home/xiaoxiao/myAgent
sudo install -d -o xiaoxiao -g xiaoxiao -m 750 /home/xiaoxiao/myAgent/data

# 2. 装依赖（每条命令都显式指定项目目录，不依赖当前终端所在位置）
curl -LsSf https://astral.sh/uv/install.sh | sudo -u xiaoxiao sh
sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv sync --frozen --no-dev --extra postgres'

# 3. 配置
sudo -u xiaoxiao cp /home/xiaoxiao/myAgent/.env.example /home/xiaoxiao/myAgent/.env
sudo -u xiaoxiao nano /home/xiaoxiao/myAgent/.env

# 4. 建表（必须先迁移成功，再启动 API）
sudo -u xiaoxiao sh -c 'cd /home/xiaoxiao/myAgent && /home/xiaoxiao/.local/bin/uv run alembic upgrade head'

# 5. 交给 systemd
sudo cp /home/xiaoxiao/myAgent/deploy/xiaoxiao.service /etc/systemd/system/xiaoxiao.service
sudo systemctl daemon-reload
sudo systemctl enable --now xiaoxiao
journalctl -u xiaoxiao -f
```

数据目录权限为 `750`：只有目录所有者 `xiaoxiao` 和所属组成员可进入/读取，其他用户无权访问。备份任务请以 root 运行，或把专用备份账号加入目录所属组并按需授权；不要为了让备份脚本工作而把数据目录改成 `777`。备份文件应写到 `data/` 之外的独立目录或备份存储。

---

## 四、nginx（HTTPS + WSS）

```bash
PROJECT_DIR=/home/xiaoxiao/myAgent
sudo cp "$PROJECT_DIR/deploy/nginx-xiaoxiao.conf" /etc/nginx/conf.d/nginx-xiaoxiao.conf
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
- **下发不会重复**：同一任务的下发靠数据库条件更新抢占（`claim_for_dispatch`），
  多副本 / uvicorn 多 worker 同时接到 approve 也只会有一次执行。
  验证：`uv run python scripts/stress_claim.py -w 20 -r 10`（本机 SQLite 或 PG 都行）。
- **提醒轮询器仍是"每个进程各扫一遍"**：多副本时同一个到期提醒可能被推两次。
  多副本部署前先只让一个实例负责推送（或把 NOTIFY_CHANNEL 设成 log 由外部统一发）。
- **checkpointer**：默认 SQLite 文件 `data/langgraph_checkpoints.db`；用 PostgreSQL 时
  需要额外装 `uv sync --extra postgres`（LangGraph 状态写进同一个 PG 库）。
- SQLite 适合单机自用；多客户端/多副本请用 PostgreSQL。
