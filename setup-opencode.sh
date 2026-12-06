#!/bin/sh
set -eu
[ "$(id -u)" = 0 ] || { echo 'Run as root.'; exit 1; }
src=$(readlink -f "$(command -v opencode)")
# Official curl installation provides a standalone Linux ELF executable, not an npm shim.
python3 - "$src" <<'PY'
import sys
with open(sys.argv[1], 'rb') as f:
    if f.read(4) != b'\x7fELF':
        raise SystemExit('Install the official standalone OpenCode v2 binary first; npm wrappers are not copied.')
PY
if [ "$src" != /opt/market-agent/bin/opencode ]; then
  install -o root -g root -m 0755 "$src" /opt/market-agent/bin/opencode
fi
cd /opt/market-agent/reviewer
runuser -u market-analyst -- env HOME=/var/lib/market-analyst PWD=/opt/market-agent/reviewer /opt/market-agent/bin/opencode --version
echo 'Binary installed. Authenticate separately as market-analyst; no root credentials copied.'
