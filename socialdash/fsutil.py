"""Atomic file writes, one implementation for the project: a tmp file alongside + os.replace."""
import os
import tempfile
from pathlib import Path


def write_bytes_atomic(path: Path, payload: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            # mkstemp gives 0600, but a web server running as another user serves the page. The mode is
            # set via the descriptor: the tmp name in a shared folder can be swapped for a symlink.
            if hasattr(os, "fchmod"):   # on Windows only since 3.13
                os.fchmod(fh.fileno(), 0o644)
            fh.write(payload)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_atomic(path: Path, text: str) -> None:
    """Text as UTF-8 without newline translation: a tmp file in the same folder + os.replace."""
    write_bytes_atomic(Path(path), text.encode("utf-8"))
