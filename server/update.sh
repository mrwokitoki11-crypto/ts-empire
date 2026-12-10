#!/usr/bin/env bash
# Pull the latest code and restart the order bot.
cd "$(dirname "$0")/.." && git pull -q && pm2 restart ts-orders && echo "✔ ts-orders updated"
