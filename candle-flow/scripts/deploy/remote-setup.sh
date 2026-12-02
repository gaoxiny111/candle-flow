#!/bin/bash
# Run on the Ubuntu 轻量 server as root after the project is unpacked to /opt/candle-flow
set -euo pipefail

APP=/opt/candle-flow
BACKEND="$APP/backend"

export DEBIAN_FRONTEND=noninteractive

if ! swapon --show | grep -q .; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

apt-get update
apt-get install -y python3 python3-venv python3-pip tar curl ca-certificates

id -u www-data >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin www-data

python3 -m venv "$BACKEND/.venv"
"$BACKEND/.venv/bin/pip" install -U pip wheel
"$BACKEND/.venv/bin/pip" install -r "$BACKEND/requirements.txt"
# rapidocr 依赖的 opencv 完整版在无头服务器会因 libGL.so.1 缺失无法 import，
# 用 headless 版替换（两者提供同一个 cv2 模块，功能满足 OCR 需求）。
"$BACKEND/.venv/bin/pip" uninstall -y opencv-python || true
"$BACKEND/.venv/bin/pip" install --force-reinstall "opencv-python-headless>=4.5.1.48"
"$BACKEND/.venv/bin/pip" install httpx==0.27.2

mkdir -p "$BACKEND/data/pay/claims"
chown -R www-data:www-data "$APP"
chmod 640 "$BACKEND/.env" || true

install -m 644 "$APP/scripts/deploy/candle-flow.service" /etc/systemd/system/candle-flow.service
# Optional independent worker (disable in-process scheduler via env on API unit if enabled)
if [ -f "$APP/scripts/deploy/candle-flow-daily.service" ]; then
  install -m 644 "$APP/scripts/deploy/candle-flow-daily.service" /etc/systemd/system/candle-flow-daily.service
fi
if [ -f "$APP/scripts/deploy/candle-flow-daily.timer" ]; then
  install -m 644 "$APP/scripts/deploy/candle-flow-daily.timer" /etc/systemd/system/candle-flow-daily.timer
  systemctl daemon-reload
  systemctl enable --now candle-flow-daily.timer || true
fi
systemctl daemon-reload
systemctl enable --now candle-flow

mkdir -p /etc/cloudflared
CRED_SRC="$APP/scripts/deploy/tunnel-credentials.json"
if [ -f "$CRED_SRC" ]; then
  install -m 600 "$CRED_SRC" /etc/cloudflared/f3eb03d8-7017-488e-9176-79377668ea3f.json
fi
install -m 644 "$APP/scripts/deploy/cloudflared.yml" /etc/cloudflared/config.yml

if [ ! -x /usr/local/bin/cloudflared ]; then
  ARCH=$(uname -m)
  if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
    CF_URL="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64"
  else
    CF_URL="https://github.com/cloudflare/cloudflared/releases/download/2025.8.1/cloudflared-linux-amd64"
  fi
  if ! curl -fL --connect-timeout 20 --max-time 180 "https://ghfast.top/$CF_URL" -o /usr/local/bin/cloudflared; then
    curl -fL --connect-timeout 20 --max-time 180 "$CF_URL" -o /usr/local/bin/cloudflared
  fi
  chmod +x /usr/local/bin/cloudflared
fi

# cloudflared 2025.8.1 起 `service install` 不再接受 --config 子命令参数
# （会打印整段 usage 并以非 0 退出）；--config 是全局 flag，必须放在子命令之前。
# 服务单元已存在时跳过安装，保证重复部署幂等。写法与 install-cloudflared.sh 保持一致。
if [ ! -f /etc/systemd/system/cloudflared.service ]; then
  /usr/local/bin/cloudflared --config /etc/cloudflared/config.yml service install || true
fi
systemctl enable --now cloudflared
systemctl restart candle-flow
systemctl restart cloudflared || true

sleep 2
curl -fsS http://127.0.0.1:8002/api/v1/health || true
echo "SETUP_OK"
