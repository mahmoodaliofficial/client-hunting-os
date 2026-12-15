#!/usr/bin/env bash
set -euo pipefail

echo "============================================================"
echo " AI Client-Hunting OS — Ubuntu / Oracle Cloud VM Setup"
echo "============================================================"

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

echo "[1/6] Updating apt & installing base system dependencies..."
sudo apt-get update -y
sudo apt-get install -y \
  python3 python3-venv python3-pip python3-dev build-essential \
  ca-certificates curl wget gnupg git \
  libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
  libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
  libxrandr2 libgbm1 libasound2t64 || sudo apt-get install -y libasound2

echo "[2/6] Checking swap space for low-RAM VMs (1GB–2GB)..."
TOTAL_SWAP_MB=$(free -m | awk '/^Swap:/ {print $2}')
if [ "${TOTAL_SWAP_MB:-0}" -lt 1024 ]; then
  echo "  -> Low swap detected (${TOTAL_SWAP_MB}MB). Creating 2GB /swapfile for Chromium safety..."
  if [ ! -f /swapfile ]; then
    sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
    sudo swapon /swapfile
    if ! grep -q '/swapfile' /etc/fstab; then
      echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
    fi
  fi
else
  echo "  -> Swap already configured (${TOTAL_SWAP_MB}MB)."
fi

echo "[3/6] Creating Python virtual environment (.venv)..."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip wheel

echo "[4/6] Installing Python dependencies..."
pip install -r requirements.txt

echo "[5/6] Installing Playwright Chromium browser & OS libraries..."
.venv/bin/playwright install chromium
sudo .venv/bin/playwright install-deps chromium

echo "[6/6] Preparing .env and instance directories..."
mkdir -p instance/uploads
if [ ! -f .env ]; then
  cp .env.example .env
  GENERATED_SECRET=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
  sed -i "s/^SECRET_KEY=.*/SECRET_KEY=${GENERATED_SECRET}/" .env
  echo "  -> Created .env from .env.example with a fresh SECRET_KEY."
  echo "  -> IMPORTANT: Edit .env to set ADMIN_USERNAME and ADMIN_PASSWORD!"
fi

echo ""
echo "============================================================"
echo " Setup Complete!"
echo " Test manually:  source .venv/bin/activate && python run.py"
echo " Systemd setup:  sudo cp client_hunter.service /etc/systemd/system/"
echo "                 sudo systemctl daemon-reload"
echo "                 sudo systemctl enable --now client_hunter"
echo "============================================================"
