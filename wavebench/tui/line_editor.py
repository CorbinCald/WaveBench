"""Readline-style inline prompt editor.

``_read_line`` implements a one-line text input with:
  - left/right/home/end navigation and Ctrl+left/right word jumps
  - backspace/delete
  - Ctrl+A / Ctrl+E / Ctrl+K / Ctrl+U / Ctrl+W emacs editing bindings
  - up/down for history
  - bracketed-paste support (``\\033[200~ … \\033[201~``)
  - ``_TabEscape`` raised on Tab or Escape to signal navigation back

``_redraw_input`` is the redraw helper that scrolls horizontally when the
buffer is wider than the terminal, keeping the cursor visible.

Both require raw TTY access; in a non-TTY environment they degrade to the
built-in ``input()`` (no line editing).
"""

from __future__ import annotations

import os
import re
import select
import shutil
import sys
import time
import unicodedata
from collections.abc import Callable

try:
    import termios
    import tty

    _HAS_TTY = True
except ImportError:
    _HAS_TTY = False

from wavebench.tui.clock import FRAME_SECONDS, MIN_WAIT_SECONDS
from wavebench.tui.styles import _vlen


class _TabEscape(Exception):
    """Raised when Tab or Escape is pressed to navigate back."""

    pass


def _read_csi(fd: int) -> bytes:
    """Consume a whole key sequence after ESC [ so modifiers never become text."""
    sequence = bytearray()
    while select.select([fd], [], [], 0.05)[0]:
        part = os.read(fd, 1)
        if not part:
            break
        sequence.extend(part)
        if b"@" <= part <= b"~":
            return bytes(sequence)
    return b""


def _word_start(buf: list[str], cursor: int, *, forward: bool) -> int:
    """Jump between whitespace-delimited words, clamping at either end."""
    if forward:
        while cursor < len(buf) and not buf[cursor].isspace():
            cursor += 1
        while cursor < len(buf) and buf[cursor].isspace():
            cursor += 1
    else:
        while cursor and buf[cursor - 1].isspace():
            cursor -= 1
        while cursor and not buf[cursor - 1].isspace():
            cursor -= 1
    return cursor


def _cell_width(ch: str) -> int:
    if unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _redraw_input(prompt: str, buf: list[str], cursor: int) -> None:
    """Keep the edit position visible without wrapping onto the next row."""
    term_w = shutil.get_terminal_size((80, 24)).columns
    avail = max(1, term_w - _vlen(prompt) - 1)

    # Center the cursor when possible. Count terminal cells only around the
    # cursor so arrow navigation stays cheap even for a very long paste.
    start = end = cursor
    left = back = 0
    while start and left + (width := _cell_width(buf[start - 1])) <= avail // 2:
        start -= 1
        left += width
    while end < len(buf) and left + back + (width := _cell_width(buf[end])) <= avail:
        end += 1
        back += width
    # Near the end of the line, use spare space for earlier text.
    while start and left + back + (width := _cell_width(buf[start - 1])) <= avail:
        start -= 1
        left += width

    visible = "".join(buf[start:end])
    sys.stdout.write(f"\r{prompt}{visible}\033[K")
    if back > 0:
        sys.stdout.write(f"\033[{back}D")
    sys.stdout.flush()


def _read_line(
    prompt: str,
    history: list[str] | None = None,
    on_idle: Callable | None = None,
    idle_timeout: float = FRAME_SECONDS,
) -> str:
    """Read a line with basic editing and history.

    Supports left/right, Ctrl+left/right, home/end, backspace/delete, Ctrl+A/E/K/U/W,
    up/down for history, and raises *_TabEscape* on Tab or Escape.
    If *on_idle* is provided, it is called every *idle_timeout* seconds, between
    keystrokes if need be. Returning True asks the editor to repaint its text and
    cursor after a screen redraw.
    """
    if not _HAS_TTY:
        return input(re.sub(r"\033\[[0-9;]*m", "", prompt))

    sys.stdout.write(prompt)
    sys.stdout.flush()

    buf: list[str] = []
    cursor = 0
    hist = list(history or [])
    hist.append("")
    hist_pos = len(hist) - 1

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    idle_due = time.monotonic() + idle_timeout
    try:
        # TCSANOW, not the default TCSAFLUSH: someone who picks a mode and
        # keeps typing must not have those first prompt characters discarded.
        tty.setraw(fd, when=termios.TCSANOW)
        sys.stdout.write("\033[?2004h")  # enable bracketed paste
        sys.stdout.flush()
        while True:
            # Count time spent typing and drawing, so neither holds the animation back.
            wait = max(MIN_WAIT_SECONDS, idle_due - time.monotonic()) if on_idle else None
            ready, _, _ = select.select([fd], [], [], wait)
            if not ready:
                idle_due = time.monotonic() + idle_timeout
                if on_idle and on_idle() is True:
                    _redraw_input(prompt, buf, cursor)
                continue
            raw = os.read(fd, 1)
            if not raw:
                continue
            b = raw[0]
            if b >= 0xC0:
                if b < 0xE0:
                    raw += os.read(fd, 1)
                elif b < 0xF0:
                    raw += os.read(fd, 2)
                else:
                    raw += os.read(fd, 3)
            ch = raw.decode("utf-8", errors="replace")

            if ch == "\x1b":
                esc_ready, _, _ = select.select([fd], [], [], 0.05)
                if not esc_ready:
                    raise _TabEscape()
                if os.read(fd, 1) != b"[":
                    raise _TabEscape()
                key = _read_csi(fd)
                if (key == b"A" and hist_pos > 0) or (key == b"B" and hist_pos < len(hist) - 1):
                    hist[hist_pos] = "".join(buf)
                    hist_pos += -1 if key == b"A" else 1
                    buf = list(hist[hist_pos])
                    cursor = len(buf)
                elif key == b"C":
                    cursor = min(cursor + 1, len(buf))
                elif key == b"D":
                    cursor = max(cursor - 1, 0)
                elif key in (b"1;5C", b"1;5D"):
                    cursor = _word_start(buf, cursor, forward=key == b"1;5C")
                elif key == b"H":
                    cursor = 0
                elif key == b"F":
                    cursor = len(buf)
                elif key == b"3~" and cursor < len(buf):
                    buf.pop(cursor)
                elif key == b"200~":
                    paste = bytearray()
                    while not paste.endswith(b"\033[201~"):
                        part = os.read(fd, 1)
                        if not part:
                            break
                        paste.extend(part)
                    text = paste.removesuffix(b"\033[201~").decode("utf-8", errors="replace")
                    paste_chars = [c for c in text.replace("\n", " ") if c.isprintable()]
                    buf[cursor:cursor] = paste_chars
                    cursor += len(paste_chars)
                _redraw_input(prompt, buf, cursor)

            elif ch == "\t":
                raise _TabEscape()

            elif ch in ("\r", "\n"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return "".join(buf)

            elif ch == "\x03":
                raise KeyboardInterrupt()

            elif ch == "\x04" and not buf:
                raise EOFError()

            elif ch in ("\x7f", "\b") and cursor > 0:
                buf.pop(cursor - 1)
                cursor -= 1
                _redraw_input(prompt, buf, cursor)

            elif ch == "\x01":
                cursor = 0
                _redraw_input(prompt, buf, cursor)

            elif ch == "\x05":
                cursor = len(buf)
                _redraw_input(prompt, buf, cursor)

            elif ch == "\x0b":
                buf = buf[:cursor]
                _redraw_input(prompt, buf, cursor)

            elif ch == "\x15":
                buf = buf[cursor:]
                cursor = 0
                _redraw_input(prompt, buf, cursor)

            elif ch == "\x17":
                start = _word_start(buf, cursor, forward=False)
                del buf[start:cursor]
                cursor = start
                _redraw_input(prompt, buf, cursor)

            elif ch.isprintable():
                buf.insert(cursor, ch)
                cursor += 1
                # Defer redraw while more input is immediately available
                # (batches rapid input like paste in non-bracketed terminals)
                if not select.select([fd], [], [], 0)[0]:
                    _redraw_input(prompt, buf, cursor)
    except _TabEscape:
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
        raise
    except (KeyboardInterrupt, EOFError):
        sys.stdout.write("\r\n")
        sys.stdout.flush()
        raise
    finally:
        sys.stdout.write("\033[?2004l")  # disable bracketed paste
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
