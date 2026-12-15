"""Reading JSONL that survives a truncated tail."""
import json
from pathlib import Path


def read_jsonl(path: Path) -> list[dict]:
    """A list of dicts from the file; no file -> []. Empty, broken and non-dict lines are skipped."""
    path = Path(path)
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows
