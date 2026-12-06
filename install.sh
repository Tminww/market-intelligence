#!/bin/sh
set -eu
[ "$(id -u)" = 0 ] || { echo 'Run as root.'; exit 1; }
cd "$(dirname "$0")"
command -v python3 >/dev/null
command -v systemctl >/dev/null
python3 -c 'import sys, sqlite3, zoneinfo; assert sys.version_info >= (3, 11); zoneinfo.ZoneInfo("Europe/Moscow")'
if ! getent passwd market-agent >/dev/null; then
  useradd --system --user-group --home-dir /var/lib/market-agent --shell /usr/sbin/nologin market-agent
fi
install -d -m 0755 /opt/market-agent
install -d -m 0750 -o root -g market-agent /etc/market-agent
install -d -m 0700 -o market-agent -g market-agent /var/lib/market-agent
install -m 0755 agent.py /opt/market-agent/agent.py
if [ ! -e /etc/market-agent/config.json ]; then
  install -m 0640 -o root -g market-agent config.json /etc/market-agent/config.json
fi
if [ ! -e /etc/market-agent/telegram.env ]; then
  install -m 0600 -o root -g root /dev/null /etc/market-agent/telegram.env
  printf 'TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n' > /etc/market-agent/telegram.env
fi
install -m 0644 systemd/market-agent.service /etc/systemd/system/market-agent.service
install -m 0644 systemd/market-agent.timer /etc/systemd/system/market-agent.timer
systemctl daemon-reload
echo 'Installed. Timer NOT enabled. Configure Telegram and test before enabling.'
