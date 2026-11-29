"""Console + daily file logging."""
from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

FORMAT = "[%(asctime)s.%(msecs)03d] [%(levelname).3s] [%(name)s] %(message)s"


def setup(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    files = logging.handlers.TimedRotatingFileHandler(log_dir / "node.log", when="midnight", backupCount=14,
                                                      encoding="utf-8")
    for handler in (console, files):
        handler.setFormatter(logging.Formatter(FORMAT, "%H:%M:%S"))
        root.addHandler(handler)
    logging.getLogger("websockets").setLevel(logging.WARNING)


def get(name: str) -> logging.Logger:
    return logging.getLogger(name)
