#!/usr/bin/env bash
# Runs every regression check: server protocol, canvas behaviour, reconnect,
# protocol messages and the layout sweep. No network, no aiohttp needed.
set -euo pipefail
cd "$(dirname "$0")/.."

work="$(mktemp -d)"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

# The client ships as one inline <script>; extract it for the node harnesses.
python3 - "$work/client.js" <<'PY'
import pathlib
import re
import sys

html = pathlib.Path("index.html").read_text()
match = re.search(r"<script[^>]*>\n(.*?)\n\s*</script>", html, re.S)
if not match:
    raise SystemExit("no inline <script> block found in index.html")
pathlib.Path(sys.argv[1]).write_text(match.group(1))
PY

status=0

echo "== server =="
PYTHONPYCACHEPREFIX="$work/pyc" python3 tests/server_checks.py || status=1

for check in client_canvas client_reconnect client_proto layout_check; do
  echo "== ${check} =="
  CLIENT_JS="$work/client.js" node "tests/${check}.js" || status=1
done

if [ "${1:-}" = "--soak" ]; then
  echo "== soak =="
  PYTHONPYCACHEPREFIX="$work/pyc" python3 tests/soak.py || status=1
fi

exit "$status"
