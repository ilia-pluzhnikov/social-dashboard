"""Ctx: the snapshot folder, "now" and the config for the render blocks."""
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Config
from .jsonl import read_jsonl
from .timeutil import local_date


@dataclass
class Ctx:
    data_dir: Path
    now: datetime
    config: Config = field(default_factory=Config)
    _snapshots: dict[str, list[dict]] = field(default_factory=dict, init=False,
                                              repr=False, compare=False)

    @classmethod
    def from_config(cls, config: Config, now: datetime) -> "Ctx":
        return cls(data_dir=config.data_dir, now=now, config=config)

    @property
    def today(self) -> str:
        """Today's date in the local day (timeutil.set_utc_offset)."""
        return local_date(self.now)

    def enabled(self, name: str) -> bool:
        return self.config.enabled(name)

    def settings(self, name: str) -> dict:
        """The source settings from the config; disabled or not described -> {}."""
        return self.config.source(name)

    def snapshots(self, key: str) -> list[dict]:
        """All snapshots of data_dir/<key>.jsonl; the file is read once per instance."""
        if key not in self._snapshots:
            self._snapshots[key] = read_jsonl(self.data_dir / f"{key}.jsonl")
        return self._snapshots[key]

    def latest(self, key: str) -> dict | None:
        """The last snapshot whose data is an object; none -> None."""
        for snap in reversed(self.snapshots(key)):
            if isinstance(snap.get("data"), dict):
                return snap
        return None
