"""Name, region and player address agreed with the Main Server.

The Main Server's record is what the manager shows. A field edited on this node (panel, config.toml, environment) is
proposed in the hello and wins; an edit made in the manager comes back in the welcome or an `identity` message and is
written to config.toml here. `data/identity.json` remembers the last agreed values, which is how the two are told apart.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from . import log
from .fsutil import atomic_write

if TYPE_CHECKING:
    from .config import Config

logger = log.get("Identity")
FIELDS = ("name", "region", "public_host")


class IdentitySync:
    def __init__(self, cfg: "Config"):
        self.cfg = cfg
        self.path: Path = cfg.data_dir / "identity.json"
        self.agreed: dict[str, str] | None = None
        # The local value the manager last replaced. An environment variable brings it back on every start; that is not a new edit.
        self.replaced: dict[str, str] = {}
        self.error = ""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.agreed = {k: str(raw["agreed"].get(k, "")) for k in FIELDS}
            self.replaced = {k: str(v) for k, v in (raw.get("replaced") or {}).items() if k in FIELDS}
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            pass

    def _local(self) -> dict[str, str]:
        return {k: str(getattr(self.cfg, k) or "") for k in FIELDS}

    def proposal(self) -> dict[str, str]:
        local = self._local()
        if self.agreed is None:
            # First link with a Main Server that syncs. Only the name: region and address there were set on purpose.
            return {"name": local["name"]} if local["name"] and local["name"] != "node" else {}
        return {k: v for k, v in local.items()
                if v != self.agreed[k] and v != self.replaced.get(k) and (v or k == "region")}

    def edited(self, *fields: str) -> None:
        """The operator saved these fields on the panel: propose them even if the manager replaced that value before."""
        for key in fields:
            self.replaced.pop(key, None)

    def accept(self, block) -> bool:
        """Takes the Main Server's values. True when something here changed."""
        if not isinstance(block, dict) or not str(block.get("name") or "").strip():
            return False   # an older Main Server
        from .config import save_node_settings
        self.error = str(block.get("error") or "")
        local, changes = self._local(), {}
        for key in FIELDS:
            value = str(block.get(key) or "").strip()
            if value != local[key] and (value or key == "region"):
                changes[key] = value
                self.replaced[key] = local[key]
        if changes:
            try:
                save_node_settings(self.cfg, **changes)
            except (OSError, ValueError) as ex:
                logger.warning(f"could not save {changes} from the Main Server: {ex}")
                return False
            logger.info(f"identity from the Main Server: {changes}")
        if self.error:
            logger.warning(f"the Main Server kept its own identity for this node: {self.error}")
        self.agreed = self._local()
        try:
            atomic_write(self.path, json.dumps({"agreed": self.agreed, "replaced": self.replaced}, indent=2))
        except OSError as ex:
            logger.warning(f"could not write {self.path}: {ex}")
        return bool(changes)
