BLRC Community Node — Game Files Directory (v1.40 Required)
===========================================================

Place your unmodified Blacklight: Retribution v1.40 'Live' files in this folder
so that the directory layout matches:

  client/
    Binaries/Win32/BLR.exe     (and required Win32 DLLs)
    Engine/                    (cooked engine packages & config)
    FoxGame/                   (CookedPCConsole/, Config/, DLC/, Localization/)

Why game files are required:
  Stock BLR.exe v1.40 (Steam App 209870, Depot 209871) acts as the authoritative
  Unreal Engine 3 dedicated server in memory and loads map, weapon, and DLC .upk
  packages from Engine/ and FoxGame/ for MasterMap network replication.

  Expected BLR.exe SHA-256:
    4032ed1c45e717757a280e4cfe2408bb0c4e366676b785f0ffd177c3054c13a5

Tip — Trim a full ~20 GB 'Live' folder down to ~0.9 GB (drops unused textures/audio):
  Docker:
    docker compose run --rm -v "/path/to/Blacklight Retribution/Live:/full-game:ro" blr-node build-client
  Python:
    python -m blr_node build-client --source "/path/to/Blacklight Retribution/Live" --dest "./client"

All game files copied into client/ are gitignored automatically.
