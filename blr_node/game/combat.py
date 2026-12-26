"""Human-victim combat counters for Human players only missions.

Fill bots are bPlayerBot, so PRI.Kills and weapon headshots include bot victims. This tracker
samples LastHitBy / Health / bLastHitWasHeadShot during a live match and credits a human killer
only when the victim is not a bot.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Combatant:
    player_id: int
    user_id: int
    bot: bool
    deaths: int
    health: int
    pawn: int = 0
    controller: int = 0
    last_hit_by: int = 0
    headshot: bool = False
    weapon_suffix: str = ""  # weapon in hand
    pri: int = 0
    weapon_kills: dict[str, int] | None = None  # kills per weapon as the game counts them; only read after a death


@dataclass
class CombatTracker:
    prev: dict[int, Combatant] = field(default_factory=dict)
    by_user: dict[int, dict[str, int]] = field(default_factory=dict)
    weapon_kills: dict[int, dict[str, int]] = field(default_factory=dict)

    def reset(self) -> None:
        self.prev.clear()
        self.weapon_kills.clear()
        self.by_user.clear()

    def for_user(self, user_id: int) -> dict[str, int]:
        return dict(self.by_user.get(int(user_id), {}))

    def observe(self, rows: list[Combatant]) -> None:
        by_controller = {row.controller: row for row in rows if row.controller}
        gained = {row.player_id: self._gained(row) for row in rows if row.weapon_kills is not None}
        for row in rows:
            previous = self.prev.get(row.player_id)
            if previous is not None:
                self._credit(previous, row, by_controller, gained)
            self.prev[row.player_id] = row

    def _gained(self, row: Combatant) -> list[str]:
        """Weapons this player killed with since the last read, one entry per kill."""
        known = self.weapon_kills.get(row.player_id)
        self.weapon_kills[row.player_id] = dict(row.weapon_kills)
        if known is None and row.player_id not in self.prev:
            return []  # first sight of the player: older kills are not new
        known = known or {}
        return [suffix for suffix, kills in row.weapon_kills.items() for _ in range(kills - known.get(suffix, 0))]

    def _credit(self, previous: Combatant, row: Combatant, by_controller: dict[int, Combatant],
                gained: dict[int, list[str]]) -> None:
        killer = by_controller.get(row.last_hit_by) or by_controller.get(previous.last_hit_by)
        if killer is None or killer.bot or killer.user_id <= 0 or killer.player_id == row.player_id:
            return
        suffix = killer.weapon_suffix or previous.weapon_suffix
        kills = gained.get(killer.player_id, [])
        for _ in range(row.deaths - previous.deaths):
            used = kills.pop(0) if kills else suffix
            if row.bot:
                continue
            self._add(killer.user_id, "kills_human", 1)
            if used:
                self._add(killer.user_id, f"kills_human_{used}", 1)
        if row.bot:
            return
        if previous.health > 0 and 0 <= row.health < previous.health:
            self._add(killer.user_id, "hits_human", 1)
            if row.headshot or previous.headshot:
                self._add(killer.user_id, "headshots_human", 1)
                if suffix:
                    self._add(killer.user_id, f"headshots_human_{suffix}", 1)

    def _add(self, user_id: int, name: str, amount: int) -> None:
        if amount <= 0:
            return
        bucket = self.by_user.setdefault(int(user_id), {})
        bucket[name] = bucket.get(name, 0) + amount
