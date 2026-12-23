#!/bin/bash
# 独立 Lima Ubuntu 24.04 VM 内准备 Docker（仅测试环境，不动宿主/生产）
set -euxo pipefail
sed -i 's|http://archive.ubuntu.com/ubuntu|https://mirrors.aliyun.com/ubuntu|g; s|http://security.ubuntu.com/ubuntu|https://mirrors.aliyun.com/ubuntu|g' /etc/apt/sources.list.d/ubuntu.sources
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y docker.io docker-compose-v2 curl ca-certificates
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'JSON'
{
  "registry-mirrors": ["https://docker.m.daocloud.io", "https://docker.1ms.run"],
  "log-driver": "json-file",
  "log-opts": {"max-size": "10m", "max-file": "3"}
}
JSON
systemctl enable --now docker
systemctl restart docker
usermod -aG docker sunchangpeng || true
docker --version
docker compose version
echo SETUP_OK
