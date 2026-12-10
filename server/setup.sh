#!/usr/bin/env bash
# TS Empire order bot setup for Ubuntu VPS.
# Usage:  bash setup.sh 'BOT_TOKEN'
set -e
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a NEEDRESTART_SUSPEND=1
DIR="$(cd "$(dirname "$0")" && pwd)"
DOMAIN="api.tsempirebd.com"
PORT=8091
ADMIN_ID=6931386172
TOKEN="$1"

if [ -z "$TOKEN" ] && [ ! -f "$DIR/.env" ]; then echo "Usage: bash setup.sh 'BOT_TOKEN'"; exit 1; fi
if [ -n "$TOKEN" ]; then
  printf 'BOT_TOKEN=%s\nADMIN_ID=%s\nPORT=%s\n' "$TOKEN" "$ADMIN_ID" "$PORT" > "$DIR/.env"
  chmod 600 "$DIR/.env"
  echo "✔ .env saved"
fi

# --- HTTPS with Caddy -------------------------------------------------------
if ! command -v caddy >/dev/null 2>&1; then
  if ss -ltnp 2>/dev/null | grep -qE ':(80|443)\s'; then
    echo "⚠ Port 80/443 is already used by another program:"
    ss -ltnp | grep -E ':(80|443)\s' || true
    echo "  Send this output to Claude. The bot will still start, but HTTPS needs that fixed."
  else
    echo "… installing Caddy (HTTPS)"
    apt-get update -qq
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gnupg >/dev/null
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq && apt-get install -y -qq caddy >/dev/null
    printf '' > /etc/caddy/Caddyfile
  fi
fi
if command -v caddy >/dev/null 2>&1; then
  if ! grep -q "$DOMAIN" /etc/caddy/Caddyfile 2>/dev/null; then
    printf '\n%s {\n    reverse_proxy 127.0.0.1:%s\n}\n' "$DOMAIN" "$PORT" >> /etc/caddy/Caddyfile
  fi
  systemctl enable --now caddy >/dev/null 2>&1 || true
  systemctl reload caddy || systemctl restart caddy
  echo "✔ Caddy serving https://$DOMAIN"
fi

# --- run with PM2 -------------------------------------------------------------
if ! command -v pm2 >/dev/null 2>&1; then
  echo "… installing PM2"
  if ! command -v npm >/dev/null 2>&1; then apt-get install -y -qq nodejs npm >/dev/null; fi
  npm install -g pm2 >/dev/null
fi
cd "$DIR"
pm2 delete ts-orders >/dev/null 2>&1 || true
pm2 start server.py --name ts-orders --interpreter python3 --cwd "$DIR"
pm2 save >/dev/null
sleep 3
if curl -fs "http://127.0.0.1:$PORT/health" >/dev/null; then
  echo "✔ Order server running (pm2 name: ts-orders)"
else
  echo "✖ Server did not start. Run: pm2 logs ts-orders --lines 30"
fi
echo "Test: open https://$DOMAIN/health in your browser (should show {\"ok\": true})"
