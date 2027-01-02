"""After a death the server sends the player where the killer looked in the last seconds, if the player's killcam has asked for
it. The work is done by aim/killer_aim.c, a job on the game thread. This only starts it, and without it a server is as before."""
from __future__ import annotations

import hashlib
from pathlib import Path
import struct

from .aim import bundle
from .engine import AIM_JOB, AIM_STATE, Engine
from .uobject import NAME, Objects

EXE_SHA256 = "4032ed1c45e717757a280e4cfe2408bb0c4e366676b785f0ffd177c3054c13a5"   # v1.40: its addresses are in the job
ABI = 0x140A1302
CODE_SIZE, STATE_SIZE, THUNK_SIZE = 0x2000, 0x4C000, 0x100
STATS = 0x18                                      # in the state
GAME, PLAYER_CLASS = 0x440, 0x294                 # WorldInfo.Game, GameInfo.PlayerControllerClass
SUPER, CHILDREN, NEXT = 0x48, 0x4C, 0x3C          # UStruct.SuperStruct, UStruct.Children, UField.Next
FLAGS, PARMS_SIZE, NATIVE = 0x84, 0x96, 0xA0      # UFunction
PROCESS_INTERNAL = 0x445EF0
# The mod asks with the first function and gets the answer through the second. name: (flags, bytes of its parameters)
FUNCTIONS = {"ServerMutate": (0x2200C2, 0x0C), "ClientPlayActorFaceFXAnim": (0x10201C2, 0x28)}


def _job(base: int) -> bytes:
    payload = bundle.load_package()
    count, = struct.unpack_from("<H", payload)
    job = bytearray(payload[2 + 2 * count:])
    if not 16 < len(job) <= CODE_SIZE or job[0] != 0xE9:
        raise ValueError("invalid killer aim build")
    for pos in struct.unpack_from(f"<{count}H", payload, 2):
        offset, = struct.unpack_from("<I", job, pos)
        if not 16 <= offset < len(job):
            raise ValueError("invalid killer aim literal")
        struct.pack_into("<I", job, pos, base + offset)
    return bytes(job)


class KillerAim:
    def __init__(self, engine: Engine, exe: Path, objects: Objects):
        with exe.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != EXE_SHA256:
                raise RuntimeError("needs the stock v1.40 executable")
        self.engine, proc = engine, engine.proc
        found = self._functions(objects)
        block = proc.alloc(CODE_SIZE + STATE_SIZE + THUNK_SIZE)   # starts as zeros
        self.state = block + CODE_SIZE
        proc.write(block, _job(block))
        proc.write(self.state, struct.pack("<5I", ABI, 1, found["ServerMutate"], found["ClientPlayActorFaceFXAnim"],
                                           self.state + STATE_SIZE))
        proc.write(engine.base + AIM_STATE, struct.pack("<I", self.state))
        proc.write(engine.base + AIM_JOB, struct.pack("<I", block))   # from the next frame on it runs

    def _functions(self, objects: Objects) -> dict[str, int]:
        """Looks only in PlayerController, which the class of the players comes from: all objects would take seconds."""
        proc, found = self.engine.proc, {}
        cls = proc.u32(proc.u32(self.engine.world_info() + GAME) + PLAYER_CLASS)
        for _ in range(32):
            if not cls or objects.name(cls) == "PlayerController":
                break
            cls = proc.u32(cls + SUPER)
        item = proc.u32(cls + CHILDREN) if cls else 0
        for _ in range(4096):
            head = proc.read(item + NAME, NEXT + 4 - NAME) if item else b""
            if len(head) != NEXT + 4 - NAME or len(found) == len(FUNCTIONS):
                break
            name = objects.names[struct.unpack_from("<i", head)[0]]
            if name in FUNCTIONS:
                flags, size = FUNCTIONS[name]
                if (proc.u32(item + FLAGS) == flags and proc.u32(item + PARMS_SIZE) & 0xFFFF == size
                        and proc.u32(item + NATIVE) == PROCESS_INTERNAL):
                    found[name] = item
            item, = struct.unpack_from("<I", head, NEXT - NAME)
        if len(found) != len(FUNCTIONS):
            raise RuntimeError(f"functions not as expected: {', '.join(sorted(set(FUNCTIONS) - set(found)))}")
        return found

    def stats(self) -> dict[str, int]:
        """Since the start of the server: requests, deaths of players who asked, messages and their characters."""
        return dict(zip(("asked", "deaths", "messages", "characters"),
                        struct.unpack("<4I", self.engine.proc.read(self.state + STATS, 16))))
