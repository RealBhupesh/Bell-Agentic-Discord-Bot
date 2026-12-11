"""Tiny atomic JSON store shared by Bell's opt-in features."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class JsonStore:
    def __init__(self, path: Path, default: dict):
        self.path = Path(path)
        self.default = default
        self.data: dict = json.loads(json.dumps(default))
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(loaded, dict):
            for key in default:
                if isinstance(loaded.get(key), type(default[key])):
                    self.data[key] = loaded[key]

    def save(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=2)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False
