# 小小 云端大脑 —— 生产镜像
#
# 构建：docker build -t xiaoxiao-cloud:1.0.0 .
# 运行：docker run --env-file .env -p 127.0.0.1:8765:8765 -v $PWD/data:/app/data xiaoxiao-cloud:1.0.0
#
# 设计要点：
#   1. 依赖与源码分两层拷贝 —— 改代码不会重装依赖，构建快；
#   2. 用 uv 装依赖（和本地开发同一条锁文件），不做 pip 手工解析；
#   3. 非 root 用户运行（容器逃逸时损失更小）；
#   4. 带 HEALTHCHECK，编排器据此判断是否重启；
#   5. 只暴露 8765，HTTPS/WSS 一律由前置 nginx 终结（见 deploy/nginx-xiaoxiao.conf）。

# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

# uv：依赖解析与安装（版本由镜像 tag 决定）
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# ---- 第 1 层：只装依赖（源码变了也不用重装）----
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra postgres --no-install-project

# ---- 第 2 层：装项目本身 ----
COPY src ./src
# 生产容器必须包含 Alembic 迁移链与云端 Agent 注册配置。
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY config/agents.yaml ./config/agents.yaml
RUN uv sync --frozen --no-dev --extra postgres

# ---- 第 3 层：运行时用户与数据目录 ----
RUN useradd --create-home --uid 10001 xiaoxiao \
    && mkdir -p /app/data \
    && chown -R xiaoxiao:xiaoxiao /app
USER xiaoxiao

EXPOSE 8765

# 健康检查直接打 /health（它会顺便报告在线执行器数量）
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3).status == 200 else 1)"

# 注意：容器里必须绑 0.0.0.0，宿主机再用 -p 127.0.0.1:8765:8765 收回来，
# 这样公网扫不到 8765，只有宿主机的 nginx 能访问。
CMD ["uvicorn", "agent.api.main:app", "--host", "0.0.0.0", "--port", "8765", "--proxy-headers", "--forwarded-allow-ips", "*"]
