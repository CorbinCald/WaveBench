"""Typing during the animated idle screen must never be lost or kernel-echoed.

The idle screens poll ``_read_key_timeout`` while painting wave frames.  Three
termios behaviours conspire against that pattern:

  - ``tty.setraw`` defaults to ``TCSAFLUSH``, which *discards unread input* —
    a key typed between two polls is destroyed before the app can read it.
  - Between polls the tty is cooked with kernel ``ECHO`` on, so the terminal
    itself paints the key at whichever cell the cursor happens to occupy.
  - Each poll's ``TCSADRAIN`` restore blocks until the frame bytes drain.

The fixes under test: :func:`hold_raw` keeps the tty raw across a whole poll
loop (no flips, no echo windows), and every reader enters raw with ``TCSANOW``
so type-ahead survives.  These tests run against a real PTY because the
failure modes live in the kernel's tty layer, not in Python.
"""

from __future__ import annotations

import os
import pty
import select
import sys
import termios
import time
import tty
from itertools import pairwise

import pytest

from wavebench.tui import clock, line_editor
from wavebench.tui.input import _read_key_timeout, hold_raw
from wavebench.tui.line_editor import _read_line

# Generous margin for master→slave data to traverse the kernel's tty buffers.
_SETTLE = 0.05


class _PtyStdin:
    """Just enough of ``sys.stdin`` for the readers: a tty-backed fd."""

    def __init__(self, fd: int):
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def isatty(self) -> bool:
        return True


@pytest.fixture
def pty_stdin(monkeypatch):
    """A real PTY wired in as stdin, starting cooked with ECHO on."""
    master, slave = pty.openpty()
    attrs = termios.tcgetattr(slave)
    attrs[3] |= termios.ICANON | termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    monkeypatch.setattr("sys.stdin", _PtyStdin(slave))
    yield master, slave
    os.close(master)
    os.close(slave)


def _readable(fd: int, timeout: float = _SETTLE) -> bool:
    return bool(select.select([fd], [], [], timeout)[0])


def test_hold_raw_disables_canonical_and_echo_then_restores(pty_stdin) -> None:
    _, slave = pty_stdin
    before = termios.tcgetattr(slave)

    with hold_raw():
        lflag = termios.tcgetattr(slave)[3]
        assert not lflag & termios.ICANON, "input must not wait for a newline"
        assert not lflag & termios.ECHO, "the kernel must not paint keystrokes"

    assert termios.tcgetattr(slave) == before


def test_key_typed_before_a_poll_survives(pty_stdin) -> None:
    """The regression itself: cooked gap, key typed, next poll must read it.

    The old ``tty.setraw(fd)`` entry used TCSAFLUSH, which destroyed the
    queued key — on the idle screen every keypress landed in such a gap, so
    typing appeared dead.
    """
    master, _ = pty_stdin
    os.write(master, b"x")
    time.sleep(_SETTLE)

    assert _read_key_timeout(0.5) == "x"


def test_tcsaflush_would_have_discarded_that_key(pty_stdin) -> None:
    """Guards the guard: prove the setup above puts the key where the old
    TCSAFLUSH entry killed it — otherwise the test above proves nothing."""
    master, slave = pty_stdin
    os.write(master, b"x")
    time.sleep(_SETTLE)

    old = termios.tcgetattr(slave)
    try:
        tty.setraw(slave)  # the historical entry: default TCSAFLUSH
        assert not _readable(slave), "TCSAFLUSH no longer discards; test moot"
    finally:
        termios.tcsetattr(slave, termios.TCSANOW, old)


def test_key_typed_before_hold_raw_survives_entry(pty_stdin) -> None:
    """``hold_raw`` enters with TCSANOW for the same reason."""
    master, _ = pty_stdin
    os.write(master, b"3")
    time.sleep(_SETTLE)

    with hold_raw():
        assert _read_key_timeout(0.5) == "3"


def test_poll_inside_hold_raw_never_flips_the_mode(pty_stdin) -> None:
    """Held polls must be pure reads: no mode change on entry (which would
    flush) and none on exit (whose TCSADRAIN stalled on wave frames)."""
    _, slave = pty_stdin

    with hold_raw():
        held = termios.tcgetattr(slave)
        assert _read_key_timeout(0.01) is None  # timeout path
        assert termios.tcgetattr(slave) == held


def test_no_kernel_echo_while_held(pty_stdin) -> None:
    """Nothing typed during the idle loop may be painted by the kernel."""
    master, _ = pty_stdin

    with hold_raw():
        os.write(master, b"z")
        assert _read_key_timeout(0.5) == "z"
        assert not _readable(master), "kernel echoed the key back"


def test_kernel_echo_returns_after_release(pty_stdin) -> None:
    """Guards the guard: with the cooked attrs restored, the same keystroke
    does echo — so the silence above is hold_raw's doing, not the PTY's."""
    master, _ = pty_stdin

    with hold_raw():
        pass
    os.write(master, b"q")

    assert _readable(master), "echo expected once cooked mode is restored"
    assert os.read(master, 1) == b"q"


def test_hold_raw_is_a_noop_without_a_tty(monkeypatch) -> None:
    """Piped stdin (tests, CI, ``wavebench < file``) must pass straight through."""

    class _NotATty:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr("sys.stdin", _NotATty())
    with hold_raw():
        pass


def test_read_key_timeout_restores_cooked_mode_when_not_held(pty_stdin) -> None:
    """Standalone calls must still clean up after themselves."""
    _, slave = pty_stdin
    before = termios.tcgetattr(slave)

    assert _read_key_timeout(0.01) is None

    assert termios.tcgetattr(slave) == before


def test_editor_restores_text_and_cursor_after_an_idle_screen_redraw(pty_stdin, capsys) -> None:
    """Resizing the wave must preserve a partially edited prompt on screen."""
    master, slave = pty_stdin
    before = termios.tcgetattr(slave)
    os.write(master, b"wave\033[D")

    def redraw_screen() -> bool:
        sys.stdout.write("\033[2J\033[9;1H")
        os.write(master, b"!\r")
        return True

    result = _read_line(
        "> ",
        on_idle=redraw_screen,
        idle_timeout=0.01,
    )

    assert result == "wav!e"
    # Repaint the existing text, then move left to the original edit position.
    assert "\033[2J\033[9;1H\r> wave\033[K\033[1D" in capsys.readouterr().out
    assert termios.tcgetattr(slave) == before


def _frame_gaps_while_editing(pty_stdin, monkeypatch, arrivals: list[float], draw_seconds: float):
    """Type at the given times on a fake clock; return the text and the time between frames."""
    master, _slave = pty_stdin
    now = 0.0
    frames: list[float] = []

    def select_on_fake_clock(readers, _writers, _errors, timeout):
        nonlocal now
        if arrivals[0] > now + timeout:
            now += timeout
            return [], [], []
        now = max(now, arrivals.pop(0))
        os.write(master, b"x" if arrivals else b"\r")
        return readers, [], []

    def draw() -> None:
        nonlocal now
        frames.append(now)
        now += draw_seconds

    monkeypatch.setattr(clock.time, "monotonic", lambda: now)
    monkeypatch.setattr(line_editor.select, "select", select_on_fake_clock)

    text = _read_line("> ", on_idle=draw)
    return text, [after - before for before, after in pairwise(frames)]


def test_editor_keeps_animating_while_a_key_repeats(pty_stdin, monkeypatch) -> None:
    """Keys closer together than frames once postponed every frame until typing stopped."""
    arrivals = [0.033 * i for i in range(1, 61)]
    text, gaps = _frame_gaps_while_editing(pty_stdin, monkeypatch, arrivals, draw_seconds=0.03)
    assert text == "x" * 59
    assert len(gaps) > 15
    assert max(gaps) < 0.12


def test_editor_animates_at_the_shared_frame_rate(pty_stdin, monkeypatch) -> None:
    """Drawing counts toward each frame, and a key delays one by at most the input gap."""
    arrivals = [0.31 * i for i in range(1, 11)]
    seconds, most_delay = arrivals[-1], len(arrivals) * clock.MIN_WAIT_SECONDS
    text, gaps = _frame_gaps_while_editing(pty_stdin, monkeypatch, arrivals, draw_seconds=0.005)
    assert text == "x" * 9
    assert seconds - most_delay <= len(gaps) * clock.FRAME_SECONDS <= seconds
    assert max(gaps) < clock.FRAME_SECONDS + clock.MIN_WAIT_SECONDS


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        (b"\033[A\r", " halo piston"),
        (b"\033[A\033[A\r", "older prompt"),
        (b"draft\033[A\033[B\r", "draft"),
    ],
)
def test_editor_recalls_legacy_history_with_arrow_keys(
    pty_stdin, tmp_state_dir, capsys, keys, expected
) -> None:
    from wavebench.__main__ import _load_query_history

    (tmp_state_dir / ".benchmark_query_history.code").write_bytes(
        b"_HiStOrY_V2_\nolder\\040prompt\n\\040halo\\040piston\n"
    )
    master, _ = pty_stdin
    with hold_raw():
        os.write(master, keys)
        result = _read_line("> ", history=_load_query_history("harness"))

    output = capsys.readouterr().out
    assert result == expected
    assert " halo piston" in output
    assert r"\040" not in output
    assert "_HiStOrY_V2_" not in output


@pytest.mark.parametrize(
    ("movement", "expected"),
    [
        (b"\033[1;5D" * 2, "one   |two three"),
        (b"\033[H\033[1;5C", "one   |two three"),
        (b"\033[1;5D" * 4, "|one   two three"),
        (b"\033[H" + b"\033[1;5C" * 4, "one   two three|"),
    ],
)
def test_editor_ctrl_arrows_move_between_word_starts(pty_stdin, movement, expected) -> None:
    master, _ = pty_stdin
    with hold_raw():
        os.write(master, b"one   two three" + movement + b"|\r")
        assert _read_line("> ") == expected


@pytest.mark.parametrize(
    ("line", "movement", "visible", "position", "back"),
    [
        ("abcdefghijklmnopqrst", b"\033[D" * 20, "abcdefghi", 0, 9),
        ("abcdefghijklmnopqrst", b"\033[H" + b"\033[C" * 20, "lmnopqrst", 20, 0),
        ("東京駅まで歩く", b"\033[D" * 3, "駅まで歩", 4, 4),
    ],
)
def test_editor_arrows_scroll_past_both_edges(
    pty_stdin, monkeypatch, capsys, line, movement, visible, position, back
) -> None:
    monkeypatch.setenv("COLUMNS", "12")
    master, _ = pty_stdin

    def check_cursor() -> None:
        cursor_move = f"\033[{back}D" if back else ""
        assert capsys.readouterr().out.endswith(f"\r> {visible}\033[K{cursor_move}")
        os.write(master, b"|\r")

    with hold_raw():
        os.write(master, b"\033[200~" + line.encode() + b"\033[201~" + movement)
        result = _read_line("> ", on_idle=check_cursor, idle_timeout=0.01)

    assert result == line[:position] + "|" + line[position:]
