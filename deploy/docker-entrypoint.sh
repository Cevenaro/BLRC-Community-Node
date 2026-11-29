#!/usr/bin/env bash
set -euo pipefail

export WINEDEBUG="${WINEDEBUG:--all}"
export WINEDLLOVERRIDES="${WINEDLLOVERRIDES:-mscoree,mshtml=}"
export DISPLAY="${DISPLAY:-:99}"
export PYTHONPATH='Z:\opt\blr-node'

cd /opt/blr-node

DATA_ROOT="${BLR_DATA_ROOT:-/data}"
CLIENT_ROOT="${BLR_CLIENT_ROOT:-/client}"
CONFIG_FILE="${DATA_ROOT}/config.toml"
WIN_CONFIG="Z:$(echo "$CONFIG_FILE" | tr '/' '\\')"
WIN_EXE="Z:$(echo "$CLIENT_ROOT" | tr '/' '\\')\\Binaries\\Win32\\BLR.exe"

start_xvfb() {
  local disp_num="${DISPLAY#:}"
  disp_num="${disp_num%%.*}"
  rm -f "/tmp/.X${disp_num}-lock" "/tmp/.X11-unix/X${disp_num}" 2>/dev/null || true
  mkdir -p /tmp/.X11-unix
  chmod 1777 /tmp/.X11-unix 2>/dev/null || true
  Xvfb "$DISPLAY" -screen 0 1280x720x24 +extension GLX +render -noreset >/dev/null 2>&1 &
  sleep 1
}

seed_config_if_missing() {
  mkdir -p "$DATA_ROOT/data" "$DATA_ROOT/logs"
  if [ ! -f "$CONFIG_FILE" ]; then
    echo "[entrypoint] Seeding initial configuration at $CONFIG_FILE ..."
    cp /opt/blr-node/config.example.toml "$CONFIG_FILE"
    wine python - "$WIN_CONFIG" "$WIN_EXE" <<'PY'
import os, json, sys
from pathlib import Path
from blr_node.config import normalize_main, set_toml_key

cfg_path = Path(sys.argv[1])
win_exe = sys.argv[2]
set_toml_key(cfg_path, "game", "exe", f"'{win_exe}'")
env = os.environ
if env.get("BLR_NODE_NAME", "").strip():
    set_toml_key(cfg_path, "node", "name", json.dumps(env["BLR_NODE_NAME"].strip()[:64]))
if env.get("BLR_NODE_REGION", "").strip():
    set_toml_key(cfg_path, "node", "region", json.dumps(env["BLR_NODE_REGION"].strip()[:32]))
if env.get("BLR_NODE_PUBLIC_HOST", "").strip():
    set_toml_key(cfg_path, "node", "public_host", json.dumps(env["BLR_NODE_PUBLIC_HOST"].strip()[:128]))
if env.get("BLR_MAIN_SERVER", "").strip():
    set_toml_key(cfg_path, "main_server", "url", json.dumps(normalize_main(env["BLR_MAIN_SERVER"])))
if env.get("BLR_MAX_SERVERS", "").strip():
    set_toml_key(cfg_path, "game", "max_servers", str(int(env["BLR_MAX_SERVERS"])))
if env.get("BLR_BOOT_CONCURRENCY", "").strip():
    set_toml_key(cfg_path, "game", "boot_concurrency", str(int(env["BLR_BOOT_CONCURRENCY"])))
PY
  fi
}

cmd="${1:-run}"

case "$cmd" in
  build-client)
    shift || true
    SRC_WIN="Z:\\full-game"
    DST_WIN="Z:$(echo "$CLIENT_ROOT" | tr '/' '\\')"
    if [ ! -f "/full-game/Binaries/Win32/BLR.exe" ]; then
      echo "ERROR: Full BLR v1.40 'Live' folder not mounted at /full-game." >&2
      echo "Run:" >&2
      echo "  docker compose run --rm -v \"/path/to/Blacklight Retribution/Live:/full-game:ro\" blr-node build-client" >&2
      exit 1
    fi
    start_xvfb
    echo "[entrypoint] Trimming BLR v1.40 client from /full-game into $CLIENT_ROOT (~0.9 GB) ..."
    exec wine python -u -m blr_node build-client --source "$SRC_WIN" --dest "$DST_WIN" "$@"
    ;;

  probe)
    shift || true
    start_xvfb
    seed_config_if_missing
    exec wine python -u -m blr_node -c "$WIN_CONFIG" probe "$@"
    ;;

  run)
    shift || true
    if [ ! -f "$CLIENT_ROOT/Binaries/Win32/BLR.exe" ]; then
      cat >&2 <<EOF
================================================================================
  BLRC Community Node — Game Files Required
================================================================================
  Could not find: $CLIENT_ROOT/Binaries/Win32/BLR.exe

  Place your unmodified Blacklight: Retribution v1.40 (Steam Depot 209871)
  'Live' files in ./client (Binaries/, Engine/, FoxGame/), or trim a ~20 GB
  Steam 'Live' folder down to ~0.9 GB using Docker:

    docker compose run --rm -v "/path/to/Blacklight Retribution/Live:/full-game:ro" blr-node build-client
================================================================================
EOF
      exit 1
    fi
    start_xvfb
    seed_config_if_missing
    echo "================================================================================"
    echo "  BLRC Community Node"
    echo "  Config     : $CONFIG_FILE"
    echo "  Web Panel  : http://127.0.0.1:${BLR_PANEL_PORT:-5176}  (check logs below for first-time setup code)"
    echo "  UDP Ports  : 8999/udp (ping) + 7777-7790/udp (game servers)"
    echo "================================================================================"
    exec wine python -u -m blr_node -c "$WIN_CONFIG" run --respawn "$@"
    ;;

  *)
    exec "$@"
    ;;
esac
