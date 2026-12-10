#!/usr/bin/env bash
# Installs BLRC Community Node natively on Debian 12/13 or Ubuntu 22.04/24.04 using Wine + Xvfb + systemd.
#
# Quick start on Ubuntu/Debian (as root):
#   sudo ./deploy/install-linux.sh --client "/path/to/Blacklight Retribution/Live" \
#       --name "Community Server" --region "US" --public-host "127.0.0.1" --main "ws://127.0.0.1:9010/node"
#
# Options:
#   --client DIR              BLR v1.40 'Live' folder (full ~20 GB Steam folder or ~0.9 GB trimmed client)
#   --name NAME               Node name shown in the server browser (default: Community Node)
#   --region CODE             Region code, e.g. US, EU, AU (default: US)
#   --public-host HOST        Host IP or domain players connect to (default: 127.0.0.1)
#   --main URL                Main Server node WebSocket (default: ws://127.0.0.1:9010/node)
#   --python-installer FILE   Local Windows Python 3.13 installer .exe (required if Wine prefix lacks Python and curl is unavailable)
#   --keep-full-client        Copy the full client instead of trimming textures/audio down to ~0.9 GB
#   --prefix DIR              Install location (default: /opt/blr)
#   --user NAME               Systemd service account (default: blr)
#   --skip-packages           Skip apt-get install of Wine, Xvfb, and 32/64-bit Mesa libraries
#   --no-probe                Skip the 40s Metro TDM smoke test before starting systemd
#   --no-start                Install the systemd service without starting it immediately
set -euo pipefail

PREFIX=/opt/blr
SVC_USER=blr
CLIENT_SRC=
NODE_NAME=
NODE_REGION=
PUBLIC_HOST=
MAIN_URL=
PY_INSTALLER=
PY_URL="https://www.python.org/ftp/python/3.13.3/python-3.13.3-amd64.exe"
TRIM_CLIENT=1
PACKAGES=1
PROBE=1
START=1
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -d "$SCRIPT_DIR/blr_node" ]; then
  HERE="$SCRIPT_DIR"
  NODE_SRC="$SCRIPT_DIR"
elif [ -d "$SCRIPT_DIR/../blr_node" ]; then
  HERE="$(cd "$SCRIPT_DIR/.." && pwd)"
  NODE_SRC="$HERE"
else
  echo "error: blr_node package not found next to $SCRIPT_DIR" >&2
  exit 1
fi

while [ $# -gt 0 ]; do
  case "$1" in
    --client) CLIENT_SRC="$2"; shift 2 ;;
    --name) NODE_NAME="$2"; shift 2 ;;
    --region) NODE_REGION="$2"; shift 2 ;;
    --public-host) PUBLIC_HOST="$2"; shift 2 ;;
    --main) MAIN_URL="$2"; shift 2 ;;
    --python-installer) PY_INSTALLER="$2"; shift 2 ;;
    --keep-full-client) TRIM_CLIENT=0; shift ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --user) SVC_USER="$2"; shift 2 ;;
    --skip-packages) PACKAGES=0; shift ;;
    --no-probe) PROBE=0; shift ;;
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
    *) echo "unknown option $1 (see -h)" >&2; exit 2 ;;
  esac
done

say() { printf '\n== %s\n' "$*"; }
die() { echo "error: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"

# Only auto-select ./client when BLR.exe is actually present (ignore empty skeleton hint directories)
if [ -z "$CLIENT_SRC" ] && [ -f "$HERE/client/Binaries/Win32/BLR.exe" ]; then
  CLIENT_SRC="$HERE/client"
fi
if [ -z "$CLIENT_SRC" ] && [ ! -f "$PREFIX/client/Binaries/Win32/BLR.exe" ]; then
  die "pass --client \"/path/to/Blacklight Retribution/Live\" (the folder containing Binaries/Win32/BLR.exe)"
fi
if [ -n "$CLIENT_SRC" ] && [ ! -f "$CLIENT_SRC/Binaries/Win32/BLR.exe" ]; then
  die "BLR.exe not found at $CLIENT_SRC/Binaries/Win32/BLR.exe"
fi

if [ "$PACKAGES" -eq 1 ]; then
  say "Installing Wine, Xvfb, curl, and 32/64-bit Mesa libraries"
  dpkg --add-architecture i386
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    wine wine64 wine32:i386 libwine libwine:i386 xvfb xauth cabextract ca-certificates curl \
    libgl1 libgl1-mesa-dri libglx-mesa0 libvulkan1 mesa-vulkan-drivers mesa-utils \
    libgl1:i386 libgl1-mesa-dri:i386 libglx-mesa0:i386 libvulkan1:i386 mesa-vulkan-drivers:i386
fi
command -v wine >/dev/null || die "wine is not installed"
command -v xvfb-run >/dev/null || die "xvfb-run is not installed"

say "Preparing $PREFIX and service account $SVC_USER"
install -d "$PREFIX"
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$PREFIX/home" --shell /usr/sbin/nologin "$SVC_USER"
chown "$SVC_USER:$SVC_USER" "$PREFIX"

rm -rf "$PREFIX/blr-node.new"
install -d "$PREFIX/blr-node.new"
for item in blr_node deploy tests config.example.toml requirements.txt; do
  [ -e "$NODE_SRC/$item" ] && cp -a "$NODE_SRC/$item" "$PREFIX/blr-node.new/$item"
done

if [ -d "$PREFIX/blr-node" ]; then
  for keep in data config.toml logs; do
    [ -e "$PREFIX/blr-node/$keep" ] && { rm -rf "$PREFIX/blr-node.new/$keep"; cp -a "$PREFIX/blr-node/$keep" "$PREFIX/blr-node.new/$keep"; }
  done
fi
rm -rf "$PREFIX/blr-node.old"
[ -d "$PREFIX/blr-node" ] && mv "$PREFIX/blr-node" "$PREFIX/blr-node.old"
mv "$PREFIX/blr-node.new" "$PREFIX/blr-node"
rm -rf "$PREFIX/blr-node.old"

if [ -d "$HERE/wheels" ]; then
  rm -rf "$PREFIX/wheels"
  cp -a "$HERE/wheels" "$PREFIX/wheels"
fi

chown -R "$SVC_USER:$SVC_USER" "$PREFIX"

export WINEPREFIX="$PREFIX/wine" WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml="
as_svc() { runuser -u "$SVC_USER" -- env WINEPREFIX="$WINEPREFIX" WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml=" HOME="$PREFIX/home" "$@"; }

say "Initializing Wine prefix at $WINEPREFIX"
as_svc xvfb-run -a wine wineboot -u >/dev/null 2>&1 || true

if ! as_svc xvfb-run -a wine python --version >/dev/null 2>&1; then
  DL_TMP=""
  if [ -z "$PY_INSTALLER" ]; then
    say "Downloading Windows Python 3.13 installer from python.org"
    DL_TMP="$PREFIX/python-3.13-amd64.exe"
    curl -fsSL "$PY_URL" -o "$DL_TMP" || die "could not download $PY_URL (pass --python-installer FILE)"
    PY_INSTALLER="$DL_TMP"
  fi
  [ -f "$PY_INSTALLER" ] || die "$PY_INSTALLER not found"
  say "Installing Windows Python 3.13 into the Wine prefix"
  cp "$PY_INSTALLER" "$PREFIX/python-installer.exe"
  chown "$SVC_USER:$SVC_USER" "$PREFIX/python-installer.exe"
  as_svc xvfb-run -a wine "$PREFIX/python-installer.exe" /quiet InstallAllUsers=1 PrependPath=1 Include_launcher=0 \
    Include_test=0 Include_doc=0
  rm -f "$PREFIX/python-installer.exe" ${DL_TMP:+"$DL_TMP"}
  as_svc xvfb-run -a wine python --version || die "Python did not install into the Wine prefix"
fi

say "Installing Python dependencies into Wine"
REQ_WIN="$(as_svc winepath -w "$PREFIX/blr-node/requirements.txt" | tr -d '\r')"
if [ -d "$PREFIX/wheels" ] && ls "$PREFIX/wheels"/*.whl >/dev/null 2>&1; then
  WHEELS_WIN="$(as_svc winepath -w "$PREFIX/wheels" | tr -d '\r')"
  as_svc xvfb-run -a wine python -m pip install --no-index --find-links "$WHEELS_WIN" -r "$REQ_WIN"
else
  as_svc xvfb-run -a wine python -m pip install --no-cache-dir -r "$REQ_WIN"
fi

if [ -n "$CLIENT_SRC" ]; then
  rm -rf "$PREFIX/client.new"
  if [ "$TRIM_CLIENT" -eq 1 ]; then
    say "Building trimmed dedicated-server client (~0.9 GB) from $CLIENT_SRC"
    SRC_WIN="$(as_svc winepath -w "$CLIENT_SRC" | tr -d '\r')"
    DST_WIN="$(as_svc winepath -w "$PREFIX/client.new" | tr -d '\r')"
    install -d -o "$SVC_USER" -g "$SVC_USER" "$PREFIX/client.new"
    (cd "$PREFIX/blr-node" && as_svc xvfb-run -a wine python -m blr_node build-client --source "$SRC_WIN" --dest "$DST_WIN")
  else
    say "Copying BLR client to $PREFIX/client"
    cp -a "$CLIENT_SRC" "$PREFIX/client.new"
  fi
  chown -R "$SVC_USER:$SVC_USER" "$PREFIX/client.new"
  rm -rf "$PREFIX/client.old"
  [ -d "$PREFIX/client" ] && mv "$PREFIX/client" "$PREFIX/client.old"
  mv "$PREFIX/client.new" "$PREFIX/client"
  rm -rf "$PREFIX/client.old"
fi

if [ ! -f "$PREFIX/blr-node/config.toml" ]; then
  say "Creating initial $PREFIX/blr-node/config.toml"
  cp "$PREFIX/blr-node/config.example.toml" "$PREFIX/blr-node/config.toml"
  chown "$SVC_USER:$SVC_USER" "$PREFIX/blr-node/config.toml"
fi

WIN_CLIENT_EXE="Z:$(echo "$PREFIX/client/Binaries/Win32/BLR.exe" | tr '/' '\\')"
(cd "$PREFIX/blr-node" && as_svc xvfb-run -a wine python - "$WIN_CLIENT_EXE" "$NODE_NAME" "$NODE_REGION" "$PUBLIC_HOST" "$MAIN_URL" <<'PY'
import json, sys
from pathlib import Path
from blr_node.config import normalize_main, set_toml_key

cfg = Path("config.toml")
exe, name, region, pub_host, main_url = sys.argv[1:6]
set_toml_key(cfg, "game", "exe", f"'{exe}'")
if name:
    set_toml_key(cfg, "node", "name", json.dumps(name[:64]))
if region:
    set_toml_key(cfg, "node", "region", json.dumps(region[:32]))
if pub_host:
    set_toml_key(cfg, "node", "public_host", json.dumps(pub_host[:128]))
if main_url:
    set_toml_key(cfg, "main_server", "url", json.dumps(normalize_main(main_url)))
PY
)

chmod 600 "$PREFIX/blr-node/data/node.key" 2>/dev/null || true
chown -R "$SVC_USER:$SVC_USER" "$PREFIX/blr-node"

say "Installing systemd service blr-node.service"
sed -e "s|^User=.*|User=$SVC_USER|" \
    -e "s|^Environment=WINEPREFIX=.*|Environment=WINEPREFIX=$PREFIX/wine|" \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=$PREFIX/blr-node|" \
    "$PREFIX/blr-node/deploy/blr-node.service" > /etc/systemd/system/blr-node.service
systemctl daemon-reload
systemctl enable blr-node >/dev/null

if [ "$PROBE" -eq 1 ]; then
  say "Smoke test: booting one local server (Metro, TDM) for 10 s"
  systemctl stop blr-node 2>/dev/null || true
  (cd "$PREFIX/blr-node" && as_svc xvfb-run -a wine python -m blr_node probe Metro TDM --seconds 10) \
    || die "the smoke test failed: see output above (verify 32-bit Mesa GL libraries and BLR v1.40 client files)"
fi

if [ "$START" -eq 1 ]; then
  systemctl restart blr-node
  say "blr-node started!"
else
  say "Installed. Start it with: sudo systemctl start blr-node"
fi

cat <<EOF

Next steps:
  1. Open required UDP ports in your firewall / router:
       sudo ufw allow 8999/udp
       sudo ufw allow 7777:7790/udp
     (Keep TCP 5176 local/LAN-only — do NOT expose 5176 to the public internet.)
  2. View logs and your one-time Web Panel setup code:
       sudo journalctl -u blr-node -f
       sudo tail -f $PREFIX/blr-node/logs/node.log
  3. Open the local Web Panel at http://127.0.0.1:5176 (or via SSH tunnel: ssh -L 5176:127.0.0.1:5176 user@host)
     to configure game server rotations, custom passwords, and check onboarding status.
EOF
