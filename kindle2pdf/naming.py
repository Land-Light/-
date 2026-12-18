"""Output filename helpers.

Keeps every capture in its own file instead of overwriting the last one.
Pure and side-effect free (``unique_path`` only *reads* the filesystem), so
both are easy to unit-test.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional


def timestamped_path(base: str | Path, when: Optional[datetime] = None) -> str:
    """Insert a ``_YYYYMMDD_HHMMSS`` stamp before the extension.

    ``kindle_book.pdf`` -> ``kindle_book_20261218_211500.pdf``. A missing
    suffix defaults to ``.pdf`` so the result is always a PDF path.
    """
    when = when or datetime.now()
    p = Path(base)
    stamp = when.strftime("%Y%m%d_%H%M%S")
    suffix = p.suffix or ".pdf"
    return str(p.with_name(f"{p.stem}_{stamp}{suffix}"))


def unique_path(base: str | Path) -> str:
    """Return ``base`` if free, else append ``_1``, ``_2`` … until unused.

    A safety net so two runs in the same second (or a reused fixed name) still
    never clobber an existing file.
    """
    p = Path(base)
    if not p.exists():
        return str(p)
    suffix = p.suffix or ".pdf"
    stem = p.stem
    i = 1
    while True:
        candidate = p.with_name(f"{stem}_{i}{suffix}")
        if not candidate.exists():
            return str(candidate)
        i += 1
