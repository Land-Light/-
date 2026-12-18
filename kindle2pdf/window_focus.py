"""Find and foreground a target window, and report its screen rectangle.

Used so the capture can target the Kindle reader window specifically rather
than the whole monitor: that keeps the taskbar, the desktop and our own
control panel out of every page.

Everything here is best-effort and fail-safe. On non-Windows platforms, when
``pygetwindow`` is unavailable, or on any error, the functions simply return
``None`` and the caller falls back to a region / full-screen capture. Nothing
in here is on the tested core path; it can only improve a run, never break it.
"""

from __future__ import annotations

import sys
import time
from typing import Optional

from .config import Region


def _foreground(win) -> None:
    """Restore and bring ``win`` to the foreground as reliably as we can."""
    try:
        import ctypes
        hwnd = getattr(win, "_hWnd", None)
        if hwnd:
            user32 = ctypes.windll.user32
            user32.ShowWindow(hwnd, 9)          # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return
    except Exception:
        pass
    try:
        win.activate()
    except Exception:
        pass


def _clip_to_monitor(region: Region) -> Region:
    """Trim a window rect to the primary monitor (maximised windows overhang)."""
    try:
        from .capture import primary_monitor_region
        mon = primary_monitor_region()
    except Exception:
        return region
    left = max(region.left, mon.left)
    top = max(region.top, mon.top)
    right = min(region.left + region.width, mon.left + mon.width)
    bottom = min(region.top + region.height, mon.top + mon.height)
    if right <= left or bottom <= top:
        return region
    return Region(left, top, right - left, bottom - top)


def focus_and_bounds(
    title_substring: str,
    *,
    exclude_title: Optional[str] = None,
    maximize: bool = True,
    settle: float = 0.5,
) -> Optional[Region]:
    """Foreground the matching window and return its (clipped) Region, or None.

    The largest visible, non-minimised window whose title contains
    ``title_substring`` wins. ``exclude_title`` skips an exact title (our own
    control panel, whose title also contains "Kindle").
    """
    if not sys.platform.startswith("win"):
        return None
    try:
        import pygetwindow as gw
    except Exception:
        return None

    try:
        needle = title_substring.lower()
        candidates = []
        for w in gw.getAllWindows():
            title = (getattr(w, "title", "") or "")
            if not title or needle not in title.lower():
                continue
            if exclude_title and title == exclude_title:
                continue
            try:
                if w.isMinimized:
                    continue
            except Exception:
                pass
            try:
                if (w.width or 0) <= 0 or (w.height or 0) <= 0:
                    continue
            except Exception:
                continue
            candidates.append(w)

        if not candidates:
            return None

        win = max(candidates, key=lambda w: (w.width or 0) * (w.height or 0))
        _foreground(win)

        # Maximise only if the window is clearly smaller than the screen, so we
        # don't toggle an already-fullscreen reader back out of fullscreen.
        if maximize and not _covers_monitor(win):
            try:
                win.maximize()
            except Exception:
                pass
        time.sleep(settle)

        region = Region(int(win.left), int(win.top), int(win.width), int(win.height))
        if not region.is_valid:
            return None
        return _clip_to_monitor(region)
    except Exception:
        return None


def _covers_monitor(win, frac: float = 0.95) -> bool:
    """True if ``win`` already spans most of the primary monitor."""
    try:
        from .capture import primary_monitor_region
        mon = primary_monitor_region()
        return (win.width or 0) >= mon.width * frac and \
               (win.height or 0) >= mon.height * frac
    except Exception:
        return False
