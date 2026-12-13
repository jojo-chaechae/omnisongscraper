#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
if [ -x .venv/bin/python ]; then
  export PATH="$PWD/.venv/bin:$PATH"
  exec .venv/bin/python -m app.main
fi
exec python3 -m app.main
