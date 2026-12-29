"""Wall-clock pacing for terminal animation.

Motion follows elapsed time, not the number of frames drawn. Frames only decide
how smooth it looks, so a busy machine or a huge terminal can draw fewer of them
while a wave still travels at its normal speed.
"""

from __future__ import annotations

import os
import sys
import time

# The unit of animation time. Every speed is given per tick, so a longer tick
# slows all motion down.
TICK_SECONDS = 0.08
# The time between frames. At this rate a crest crossing a wide terminal moves
# about one braille dot per frame, the smallest step the terminal can show.
FRAME_SECONDS = 1 / 30
# The share of one CPU core that drawing may use. Frames too costly for it are
# drawn less often, down to one per tick.
MAX_DRAW_SHARE = 1 / 3
# Leave a gap after every frame, however late it is, for input and other work.
MIN_WAIT_SECONDS = 0.02
# After a pause (an open menu, a suspended process) carry on instead of leaping ahead.
MAX_STEP_SECONDS = 0.5


def _whole_frames_cross_the_network() -> bool:
    """Whether this terminal is itself the far end of an SSH connection.

    Every byte then travels, and a slow link would hold up typing. Panes in tmux
    or Herdr have terminals of their own and forward only what changed.
    """
    try:
        return os.ttyname(sys.stdout.fileno()) == os.environ["SSH_TTY"]
    except (AttributeError, KeyError, OSError, ValueError):
        return False


class FrameClock:
    """Measure animation time in ticks and pace the frames that show it.

    Call :meth:`advance`, draw, then ask :meth:`wait` how long to pause.
    """

    def __init__(self, frame_seconds: float | None = None) -> None:
        if frame_seconds is None:
            frame_seconds = TICK_SECONDS if _whole_frames_cross_the_network() else FRAME_SECONDS
        self.tick = 0.0
        self._frame_seconds = frame_seconds
        self._frame_started = time.monotonic()
        self._cpu_started: float | None = None
        self._draw_seconds = 0.0

    def advance(self) -> float:
        """Start a frame. Returns how many ticks passed since the last one."""
        now = time.monotonic()
        steps = min(now - self._frame_started, MAX_STEP_SECONDS) / TICK_SECONDS
        self._frame_started = now
        self._cpu_started = time.thread_time()
        self.tick += steps
        return steps

    def wait(self) -> float:
        """Seconds until the next frame is due, less the time already spent on this one."""
        if self._cpu_started is not None:
            # The first call after a frame, so its drawing has just finished. CPU
            # time leaves out time spent waiting for a busy machine.
            spent = min(TICK_SECONDS, time.thread_time() - self._cpu_started)
            self._draw_seconds += (spent - self._draw_seconds) * 0.1
            self._cpu_started = None
        affordable = min(TICK_SECONDS, self._draw_seconds / MAX_DRAW_SHARE)
        due = self._frame_started + max(self._frame_seconds, affordable)
        return max(MIN_WAIT_SECONDS, due - time.monotonic())
