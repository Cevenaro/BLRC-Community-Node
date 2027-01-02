# BLRC Community Node

**Version:** `BLRC Community Node v1.09`

Standalone dedicated server supervisor and local management panel for **Blacklight: Retribution v1.40**, supporting **Docker**, **native Linux (Debian / Ubuntu via Wine + Xvfb)**, and **Windows**.

---

## How It Works

The shipping Blacklight: Retribution v1.40 executable (`BLR.exe`, Steam App `209870` / Depot `209871`) had its native `server` commandlet and `UNetDriver::InitListen` stripped out before release. `BLRC Community Node` turns the unmodified stock v1.40 `BLR.exe` into a true dedicated server by patching process memory at launch:

1. **In-Memory Dedicated Server Hooks (`blr_node/game/`):**
   - Launches `BLR.exe` suspended inside a kill-on-close process job, verifies code bytes against stock v1.40, disables client rendering/GFx viewports (`GIsClient = 0`), restores `TcpNetDriver::InitListen`, and installs an x86 tick code cave (`FEngineLoop::Tick`) with a configurable frame limiter (`tick_rate = 30`) and thread-safe engine job mailbox.
   - Calls `DLCManager.RefreshDLC()`, boots persistent `FoxEntry`, sets `GIsServer = 1` so Kismet sublevels and `PlayerStart` actors stream in, registers `&NetDriver->ObjectNotify` in `UPackage::NetObjectNotifies` so streamed map `.upk` packages populate `MasterMap` / `PackageMap`, and steers map & gamemode transitions natively across matches without disconnecting players.
2. **Local Join-Ticket Shim (`blr_node/shim/`, `data_source = "shim"`):**
   - Runs a lightweight local PWAPI stand-in on `127.0.0.1:9000-9003` and patches the server process's region host table in RAM to `127.0.0.1`. Player profiles and inventories are fetched as short-lived join tickets over the Main Server WebSocket — no game-server user account or `/etc/hosts` changes are required.
3. **Keypair Onboarding (`blr_node/identity.py` & `blr_node/link.py`):**
   - Generates a local Ed25519 keypair (`data/node.key` / `data/node.pub`) on first start — zero passwords or pre-shared tokens.
   - Connects to your configured `BLRC Main Server v1.40` (`ws://127.0.0.1:9010/node` by default). If automatic onboarding is enabled on the Main Server, pairing completes immediately; if manual approval is required (`auto_approve_onboarding = false`), your 8-character onboarding code stays queued on the Main Server for **48 hours (`172,800 s`)** and connects automatically once approved.
4. **Local Owner Web Panel (`blr_node/panel/` & `ui/`, TCP `5176`):**
   - Built-in web UI for adding/removing server instances, building map & gamemode rotations across all 24 stock maps and 13 modes (with automatic map/mode compatibility validation; the seven v3.02 maps need their DLC pack), playlists with their own mutators per match, shuffle, bot difficulty, passwords, bot counts, and `min_players`, kicking players, resetting matches, and inspecting mounted DLC packages.

---

## Sourcing v1.40 Game Files (Required for UE3 Replication)

**Game binaries and `.upk` assets are not included in this repository.** You must supply an unmodified **Blacklight: Retribution v1.40** `Live` directory (Steam App `209870`, Depot `209871`).

Why this is required:
- Each dedicated server instance runs stock `BLR.exe` (`v1.40`) and loads cooked Unreal Engine 3 `.upk` packages from `Engine/` and `FoxGame/` to simulate physics, hit detection, bots, and authoritative **`MasterMap` network replication** with connected game clients.
- Expected `BLR.exe` SHA-256:
  ```text
  4032ed1c45e717757a280e4cfe2408bb0c4e366676b785f0ffd177c3054c13a5
  ```

This repository includes an empty `client/` skeleton showing the exact folder layout expected inside `./client`:

```text
client/
├── Binaries/
│   └── Win32/          # Place BLR.exe and its Win32 DLLs here
├── Engine/             # Cooked Engine/ packages & config from Live/Engine
└── FoxGame/            # CookedPCConsole/, Config/, DLC/, Localization/ from Live/FoxGame
```

### Trimming a Full ~20 GB `Live` Folder Down to ~0.9 GB (Optional)

A dedicated server does not need `.tfc` texture caches, `.wem`/`.bnk`/`.pck` audio files, movies, or crash dumps. `build-client` copies only the `~536` essential files (`~0.90 GB`) straight into `./client` (and automatically strips client-only `dinput8.dll` / `blr.ini` proxies if present):

- **Using Docker:**
  ```bash
  docker compose build
  docker compose run --rm -v "/path/to/Blacklight Retribution/Live:/full-game:ro" blr-node build-client
  ```
- **Using Python 3.13:**
  ```bash
  python -m blr_node build-client --source "/path/to/Blacklight Retribution/Live" --dest "./client"
  ```

*(All real game files placed inside `client/` are automatically ignored by `.gitignore`.)*

---

## Hardware Sizing & Network Ports

- **RAM:** ~`0.9 GB` working set per active `BLR.exe` server instance (`4 GB` RAM comfortably hosts 2–3 servers; `8 GB` RAM hosts 5–6 servers).
- **CPU:** `2+` x86_64 cores (under Wine/Docker, keep `boot_concurrency = 2` so instances boot in pairs without saturating `wineserver`).

| Port | Protocol | Scope | Purpose |
|---|---|---|---|
| `8999` | **UDP** | Public / LAN | **Required:** Server-browser latency ping responder (clients show `2000 ms` if unreachable) |
| `7777`–`7790` | **UDP** | Public / LAN | **Required:** Dedicated game server instances (1 UDP port per server) |
| `5176` | **TCP** | Localhost / LAN only | Local Owner Web Panel (**do NOT expose `5176` to the public internet**) |
| `9010` | **TCP** | Outbound | Outbound WebSocket connection (`ws://` or `wss://`) to `BLRC Main Server v1.40` |

---

## Option A: Run with Docker (Recommended)

### 1. Configure `.env`

```bash
cp .env.example .env
```

Edit `.env` to point at your Main Server and set the address players use to join your host (`127.0.0.1` for local testing on one machine, or your LAN/public IP for remote players):

```ini
BLR_NODE_NAME=Community Node
BLR_NODE_REGION=US
BLR_MAIN_SERVER=ws://127.0.0.1:9010/node
BLR_NODE_PUBLIC_HOST=127.0.0.1
BLR_MAX_SERVERS=4
BLR_BOOT_CONCURRENCY=2
```

*(Note: if your Main Server is running on the Docker host machine itself, use `ws://host.docker.internal:9010/node` and add `extra_hosts: ["host.docker.internal:host-gateway"]` or point at the host's LAN IP.)*

### 2. Populate `./client` & Start

Ensure `./client/Binaries/Win32/BLR.exe` is present (either copied from `Live/` or built via `build-client` above), then run:

```bash
docker compose up -d
docker compose logs -f
```

On first start, the log prints your **8-character onboarding code** and your one-time **Web Panel setup code**:

```text
BLRC Community Node v1.13 (1.07-beta-r6) 'Community Node' (US), code ABCD1234, ...
panel listening on http://0.0.0.0:5176
panel setup code: a1b2c3d4  (open the page and enter it once; it is not a game password)
```

### 3. Open the Local Web Panel (`http://127.0.0.1:5176`)

- **Local machine:** Open `http://127.0.0.1:5176`.
- **Remote Linux server:** Tunnel port `5176` over SSH:
  ```bash
  ssh -L 5176:127.0.0.1:5176 user@your-server
  ```
  Open `http://127.0.0.1:5176`, enter the setup code from the logs, and create your local owner username and password (8+ characters).

---

## Option B: Native Linux Install (Debian 12/13 & Ubuntu 22.04/24.04)

`deploy/install-linux.sh` installs Wine, Xvfb, and 32/64-bit Mesa, installs Windows Python 3.13 + dependencies into `/opt/blr/wine`, trims your v1.40 `Live` client into `/opt/blr/client` (`~0.9 GB`), runs a 10-second `Metro TDM` smoke test, and starts `blr-node.service`:

```bash
sudo ./deploy/install-linux.sh \
  --client "/path/to/Blacklight Retribution/Live" \
  --name "Community Node" \
  --region "US" \
  --public-host "127.0.0.1" \
  --main "ws://127.0.0.1:9010/node"
```

Allow game and ping UDP ports in `ufw`:

```bash
sudo ufw allow 8999/udp
sudo ufw allow 7777:7790/udp
```

Manage the service:

```bash
sudo systemctl status blr-node
sudo journalctl -u blr-node -f
sudo tail -f /opt/blr/blr-node/logs/node.log
```

---

## Option C: Native Windows

Requires **64-bit Python 3.13** on Windows 10/11 or Windows Server:

```powershell
py -3.13 -m pip install -r requirements.txt

# Optional: build a trimmed ~0.9 GB dedicated-server client into .\client
py -3.13 -m blr_node build-client --source "C:\Games\Blacklight Retribution\Live" --dest ".\client"

Copy-Item config.example.toml config.toml
# Edit config.toml: set [game] exe = '...\client\Binaries\Win32\BLR.exe', [main_server] url, and [node] public_host

py -3.13 -m blr_node run --respawn
```

### As a Windows service

The BLRC Launcher installs the node this way, from the `blrc-community-node-windows.zip` of a release (Python is inside,
nothing to install first). By hand, in an administrator PowerShell:

```powershell
$node = "$env:ProgramFiles\BLRC\Community Node"
Expand-Archive blrc-community-node-windows.zip "$node\package"
& "$node\package\python\python.exe" -m blr_node service install --home $node --source "C:\Games\Blacklight Retribution\Live" --main <main server>
```

This copies the server files (~0.9 GB), opens the Windows firewall for the game servers and the browser ping, and starts
the service `BLRCCommunityNode`, which then starts with Windows. It runs under its own account without administrator
rights: it can write to `config.toml`, `data`, `logs` and the game's own folders, not to the program or `BLR.exe`. The
page listens on `127.0.0.1` only. Your router has to forward the UDP ports, unless you turn on NAT traversal.

`service install` again repairs or updates it and keeps the settings. `service uninstall --home $node` removes it and
keeps `config.toml` and `data` (the node's key); add `--delete-data` to remove those too.

`python deploy/package_windows.py` builds the zip on any system. Pushing a tag equal to the version in `VERSION` (such
as `v1.13`) publishes it.

---

## Pairing with `BLRC Main Server v1.40`

1. Start `BLRC Main Server v1.40` (default node WebSocket: `ws://127.0.0.1:9010/node`).
2. Start `BLRC Community Node`. It automatically submits an onboarding request for its Ed25519 public key (`data/node.pub`) and prints an 8-character code (also shown in **Web Panel -> Onboarding**).
3. On the Main Server:
   - If `auto_approve_onboarding = false` (default), approve the code within **48 hours** via the Main Server console (`approve <CODE>`) or CLI (`python tools/admin.py approve <CODE>`).
   - If `auto_approve_onboarding = true`, the node is approved immediately on first boot.
4. Once approved, the node connects automatically and registers its game servers in the in-game server browser.

---

## Server Customisation Notes

- **Bots:** Bots make room for players. With `bots = 8`, an empty server has 8 bots, 3 players play with 5 bots, and from 8 players on there are none. A bot leaves as soon as a player joins, and comes back within 5 seconds after one leaves. In the first match after a start the game takes at most 16. Onslaught has its own enemies and ignores this.
- **`min_players`:** Human players required in `FoxIntermission` before the match countdown begins (`1` allows solo start; `0` uses the stock default of `2`).
- **Mutators:** set per lobby, or per match in a playlist, in **Web Panel -> Game servers -> Customise** (gravity, jump, sprint, health, headshots only, forced or disabled weapons, gear, and depot items).
- **Bot tuning:** `bot_difficulty` is `stock`, `easy`, `normal`, `hard`, or `veteran`. Fine tuning is in `data/bots.toml`, written on the first start with bots.
- **Killcam:** After a death, a server sends players with the killcam mod where the killer looked in the last seconds, so that they see what the killer saw. Only the player who died gets it, and only when the mod asks for it. All other players and games notice nothing. `killcam_aim = false` under `[game]` in `config.toml` turns it off (restart the node).
- **NAT traversal (optional, off by default):** `[nat] enabled = true` lets players join without port forwarding. The BLRC Launcher has a switch for it. Players need the launcher open, and the Main Server has to support it. Each player is connected directly (ICE, with [libjuice](https://github.com/paullouisageneau/libjuice) 1.7.6, MPL-2.0, `native/juice.dll`), so a few strict routers and mobile networks can't connect. `stun.cloudflare.com` is asked for this PC's public address.
- **Rebuilding the Web Panel UI (Optional):** Pre-built assets are already in `blr_node/panel/dist/`. To rebuild after editing `ui/src/`:
  ```bash
  cd ui && npm install && npm run build
  cp -r dist/* ../blr_node/panel/dist/
  ```
- **Running Unit Tests:**
  ```bash
  python3 -B -m unittest discover -s tests
  ```

---

## Custom Maps

Put a map pack in its own folder under `FoxGame/DLC/PCConsole/` of the game files the node uses, for example `FoxGame/DLC/PCConsole/MyMap/`. The node reads the pack's `FoxMapInfo.ini` and adds its maps to the map list of the Web Panel by itself. Restart a running game server once, because the game loads its content only when it starts.

- **Approved:** every file in the folder matches, by size and SHA-256, a mod on the Main Server's approved list. Servers with it can show up in the in-game server browser.
- **This PC only:** anything else, also when one file was changed, added or removed. The server runs and you can join it on your own PC, but the node does not report it to the Main Server, so it is never listed and its matches earn nothing. The Web Panel says which file is the reason.

The server behind **Localhost** in the BLRC Launcher is different: only this PC can reach it, so the in-game browser lists every server of the node there, approved or not.

A game server loads only the map packs in its own rotation, in the order of the rotation. Players load the same packs in the same order, so every map has the same number on both sides. Adding a map from another pack therefore restarts the server.

A server with a "This PC only" map loads every map pack in the folder, because your own game does that too. To join it, your game needs the same map packs as the node. When its maps are approved later, it restarts once nobody plays on it, and is then listed.

A Main Server that has no approved list yet makes every custom map "This PC only". The seven v3.02 maps are not custom maps and work as before.

## Repository Layout

```text
.
├── blr_node/                # Supervisor, Win32/Wine memory hooks, local shim, Web Panel (:5176), DLC scanner
├── client/                  # Empty hint skeleton (Binaries/Win32/, Engine/, FoxGame/) — supply v1.40 files here
├── deploy/                  # Docker entrypoint, compose file, Debian/Ubuntu installer, Windows service script
├── ui/                      # React + Vite + Tailwind source for the local Web Panel
├── tests/                   # Standalone unit test suite
├── Dockerfile               # Container definition (Wine 10 + Python 3.13 + Xvfb + 32/64-bit Mesa)
├── docker-compose.yml       # Ready-to-run Docker Compose stack
├── .env.example             # Docker environment variable template (defaults to 127.0.0.1)
├── config.example.toml      # Node & server configuration template (defaults to 127.0.0.1)
├── requirements.txt         # Python dependencies
└── VERSION                  # Release version
```
