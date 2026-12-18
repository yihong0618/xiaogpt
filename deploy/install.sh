#!/usr/bin/env bash
# xiaogpt 部署脚本
# 流程：拉镜像（本地已有则跳过）-> 首次生成管理员密码（只保存 scrypt 哈希）-> docker compose 启动
# 敏感信息：config.yaml 只存密码哈希；API key / 密码 / cookie 由网页写入，落 secrets.yaml 密文
set -euo pipefail

DIR="${XIAOGPT_DIR:-/opt/xiaogpt}"
IMG="${XIAOGPT_IMAGE:-ghcr.io/district1655/xiaogpt:latest}"
BIND_IP="${XIAOGPT_BIND_IP:-100.64.0.1}"
LAN_IP="${XIAOGPT_LAN_IP:-192.168.31.3}"
# 容器内 XDG_CONFIG_HOME=/config，配置目录因此是 /config/xiaogpt
CFG_DIR="$DIR/data/xiaogpt"
CFG="$CFG_DIR/config.yaml"

mkdir -p "$CFG_DIR"
chmod 700 "$DIR/data" "$CFG_DIR"

if docker image inspect "$IMG" >/dev/null 2>&1; then
  echo "==> 本地已有镜像 $IMG，跳过拉取"
else
  echo "==> 拉取镜像 $IMG"
  docker pull "$IMG"
fi

# 兼容早期放在 data/ 根目录的配置
if [ -f "$DIR/data/config.yaml" ] && [ ! -f "$CFG" ]; then
  mv "$DIR/data/config.yaml" "$CFG"
fi

if [ ! -f "$CFG" ]; then
  echo "==> 首次部署：生成管理员密码"
  PW=$(head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)
  HASH=$(printf '%s' "$PW" | docker run --rm -i --entrypoint pdm "$IMG" run python -c \
    'import sys;from xiaogpt.web.auth import hash_password;sys.stdout.write(hash_password(sys.stdin.read()))')
  case "$HASH" in
    scrypt\$*) ;;
    *) echo "密码哈希生成失败：$HASH"; exit 1 ;;
  esac
  umask 077
  printf 'web:\n  enabled: true\n  host: 0.0.0.0\n  port: 9528\n  password_hash: "%s"\n' "$HASH" >"$CFG"
  printf '%s\n' "$PW" >"$DIR/INITIAL_PASSWORD.txt"
  chmod 600 "$DIR/INITIAL_PASSWORD.txt" "$CFG"
  unset PW
  echo "    初始密码已写入 $DIR/INITIAL_PASSWORD.txt（登录后请立即改密并删除该文件）"
fi

echo "==> 启动容器"
cd "$DIR"
XIAOGPT_BIND_IP="$BIND_IP" XIAOGPT_LAN_IP="$LAN_IP" docker compose up -d
sleep 10
docker compose ps
echo "==> 最近日志"
docker logs --tail 20 xiaogpt 2>&1 || true