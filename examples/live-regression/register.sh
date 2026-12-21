#!/usr/bin/env bash
set -eu
cd -- "$(dirname -- "$0")"
command -v freehand >/dev/null
command -v node >/dev/null
test -d node_modules || { echo 'Run npm ci here first.' >&2; exit 1; }
if freehand mcp | grep -q '^live-regression '; then
  echo 'live-regression is already registered. Check freehand mcp before replacing it.' >&2
  exit 1
fi
# These values expand when each application calls the MCP, including in the persistent socket key.
freehand mcp add live-regression --persistent \
  --env 'WATCH_SESSION=${FREEHAND_SESSION}' --env 'WATCH_ROOT=${PWD}' -- "$(command -v node)" "$PWD/server.mjs"
