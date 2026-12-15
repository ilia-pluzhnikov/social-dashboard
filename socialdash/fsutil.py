"""Атомарная запись файлов — одна реализация на проект: tmp рядом + os.replace."""
import os
import tempfile
from pathlib import Path


def write_bytes_atomic(path: Path, payload: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            # mkstemp даёт 0600, а страницу отдаёт веб-сервер под другим пользователем. Права —
            # по дескриптору: имя tmp в общей папке можно подменить симлинком.
            if hasattr(os, "fchmod"):   # на Windows только с 3.13
                os.fchmod(fh.fileno(), 0o644)
            fh.write(payload)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_atomic(path: Path, text: str) -> None:
    """Текст в UTF-8 без перевода строк: tmp в том же каталоге + os.replace."""
    write_bytes_atomic(Path(path), text.encode("utf-8"))
