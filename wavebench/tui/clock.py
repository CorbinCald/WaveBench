"""Wall-clock pacing for terminal animation.

Motion follows elapsed time, not the number of frames drawn. A busy machine
then shows fewer frames of a wave that still travels at its normal speed.
"""

from __future__ import annotations

import time

FRAME_SECONDS = 0.08
# Leave a gap after every frame, however late it is, for input and other work.
MIN_WAIT_SECONDS = 0.02
# After a pause (an open menu, a suspended process) carry on instead of leaping ahead.
MAX_STEP_SECONDS = 0.5


class FrameClock:
    """Measure animation time in nominal frames of ``FRAME_SECONDS``."""

    def __init__(self) -> None:
        self.tick = 0.0
        self._frame_started = time.monotonic()

    def advance(self) -> float:
        """Start a frame. Returns how many nominal frames passed since the last one."""
        now = time.monotonic()
        steps = min(now - self._frame_started, MAX_STEP_SECONDS) / FRAME_SECONDS
        self._frame_started = now
        self.tick += steps
        return steps

    def wait(self) -> float:
        """Seconds until the next frame is due, less the time already spent on this one."""
        return max(MIN_WAIT_SECONDS, self._frame_started + FRAME_SECONDS - time.monotonic())
