#!/bin/sh
set -eu
[ "$(id -u)" = 0 ] || { echo 'Run as root.'; exit 1; }
cd "$(dirname "$0")"
command -v python3 >/dev/null
command -v systemctl >/dev/null
python3 -c 'import sys, sqlite3, zoneinfo; assert sys.version_info >= (3, 11); zoneinfo.ZoneInfo("Europe/Moscow")'
for svc in market-agent market-collect market-llm market-notify market-intraday; do
  state=$(systemctl show -p ActiveState --value "$svc.service" 2>/dev/null || true)
  case "$state" in active|activating|deactivating|reloading) echo "Stop $svc.service before updating."; exit 1;; esac
done
if ! getent passwd market-agent >/dev/null; then
  useradd --system --user-group --home-dir /var/lib/market-agent --shell /usr/sbin/nologin market-agent
fi
if ! getent passwd market-analyst >/dev/null; then
  useradd --system --user-group --home-dir /var/lib/market-analyst --shell /usr/sbin/nologin market-analyst
fi
install -d -m 0755 /opt/market-agent /opt/market-agent/reviewer /opt/market-agent/bin
install -d -m 0750 -o root -g market-agent /etc/market-agent
install -d -m 0700 -o market-agent -g market-agent /var/lib/market-agent
install -d -m 0700 -o market-analyst -g market-analyst /var/lib/market-analyst
install -d -m 0755 -o root -g root /var/lib/market-agent-exchange
install -d -m 2750 -o market-agent -g market-analyst /var/lib/market-agent-exchange/input
install -d -m 2750 -o market-analyst -g market-agent /var/lib/market-agent-exchange/output
install -m 0755 agent.py llm_review.py market_policy.py intraday.py backtest.py /opt/market-agent/
install -m 0644 portfolio_policy.json /opt/market-agent/
install -m 0644 reviewer/opencode.json /opt/market-agent/reviewer/opencode.json
if [ ! -e /etc/market-agent/config.json ]; then
  install -m 0640 -o root -g market-agent config.json /etc/market-agent/config.json
fi
if [ ! -e /etc/market-agent/telegram.env ]; then
  install -m 0600 -o root -g root /dev/null /etc/market-agent/telegram.env
  printf 'TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n' > /etc/market-agent/telegram.env
fi
if [ ! -e /etc/market-agent/llm.env ]; then
  install -m 0600 -o root -g root /dev/null /etc/market-agent/llm.env
  printf 'MARKET_LLM_MODEL="openai/gpt-6-luna#high"\n' > /etc/market-agent/llm.env
fi
install -m 0644 systemd/market-agent.service systemd/market-collect.service systemd/market-llm.service systemd/market-notify.service systemd/market-agent.timer systemd/market-intraday.service systemd/market-intraday.timer /etc/systemd/system/
systemctl daemon-reload
echo 'Installed. Existing timer, portfolio, Telegram secrets and TLS bundle preserved. LLM is opt-in.'
