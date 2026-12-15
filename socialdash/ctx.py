"""Ctx — папка снимков, «сейчас» и конфиг для блоков рендера."""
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
        """Сегодняшняя дата своих суток (timeutil.set_utc_offset)."""
        return local_date(self.now)

    def enabled(self, name: str) -> bool:
        return self.config.enabled(name)

    def settings(self, name: str) -> dict:
        """Настройки источника из конфига; выключен или не описан -> {}."""
        return self.config.source(name)

    def snapshots(self, key: str) -> list[dict]:
        """Все снимки data_dir/<key>.jsonl; файл читается один раз на экземпляр."""
        if key not in self._snapshots:
            self._snapshots[key] = read_jsonl(self.data_dir / f"{key}.jsonl")
        return self._snapshots[key]

    def latest(self, key: str) -> dict | None:
        """Последний снимок, у которого data — объект; нет такого -> None."""
        for snap in reversed(self.snapshots(key)):
            if isinstance(snap.get("data"), dict):
                return snap
        return None
