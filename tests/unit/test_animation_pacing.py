"""Animation speed must follow the clock, not how quickly frames are drawn.

The waves once moved a fixed step per frame, so they slowed down whenever the
machine was busy. These tests run on a fake clock and never wait for real time.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from wavebench import __main__ as main_mod
from wavebench.tui import clock as clock_mod
from wavebench.tui.clock import FRAME_SECONDS, MAX_STEP_SECONDS, MIN_WAIT_SECONDS, FrameClock
from wavebench.tui.progress import tracker as tracker_mod


@pytest.fixture
def fake_time(monkeypatch) -> SimpleNamespace:
    current = SimpleNamespace(now=100.0)
    monkeypatch.setattr(clock_mod.time, "monotonic", lambda: current.now)
    return current


@pytest.mark.parametrize("frame_seconds", [0.02, FRAME_SECONDS, 0.31])
def test_clock_covers_the_same_distance_at_any_frame_rate(fake_time, frame_seconds) -> None:
    clock = FrameClock()
    frames = round(10 / frame_seconds)
    steps = 0.0
    for _ in range(frames):
        fake_time.now += frame_seconds
        steps += clock.advance()

    assert clock.tick == pytest.approx(frames * frame_seconds / FRAME_SECONDS)
    assert steps == pytest.approx(clock.tick)


def test_clock_carries_on_after_a_pause_instead_of_leaping_ahead(fake_time) -> None:
    clock = FrameClock()
    fake_time.now += 600
    assert clock.advance() == pytest.approx(MAX_STEP_SECONDS / FRAME_SECONDS)
    fake_time.now += FRAME_SECONDS
    assert clock.advance() == pytest.approx(1)


def test_clock_counts_drawing_time_but_always_leaves_a_gap(fake_time) -> None:
    clock = FrameClock()
    clock.advance()
    assert clock.wait() == pytest.approx(FRAME_SECONDS)
    fake_time.now += 0.03
    assert clock.wait() == pytest.approx(FRAME_SECONDS - 0.03)
    fake_time.now += 1
    assert clock.wait() == MIN_WAIT_SECONDS


def _menu_frames(monkeypatch, fake_time, draw_seconds: float) -> list[tuple[float, float]]:
    """Leave the real mode menu idle for five seconds; return each frame's time and tick."""
    frames: list[tuple[float, float]] = []
    deadline = fake_time.now + 5

    def draw(tick, _width, height):
        frames.append((fake_time.now, tick))
        fake_time.now += draw_seconds
        return [""] * height

    def read_key(timeout):
        fake_time.now += timeout
        return None if fake_time.now < deadline else "escape"

    monkeypatch.setattr(sys, "argv", ["wavebench"])
    monkeypatch.setattr(main_mod, "load_api_key", lambda: "test-key")
    monkeypatch.setattr(main_mod, "fetch_top_models", lambda *_args: ([], {}))
    monkeypatch.setattr(main_mod, "load_models", lambda: None)
    monkeypatch.setattr(main_mod, "load_config", dict)
    monkeypatch.setattr(main_mod, "render_idle_wave", draw)
    monkeypatch.setattr(main_mod, "_read_key_timeout", read_key)
    main_mod.main()
    return frames


def test_idle_menu_wave_keeps_its_speed_when_drawing_is_slow(
    monkeypatch, tmp_state_dir, fake_time
) -> None:
    for draw_seconds in (0.0, 0.03, 0.2):
        frames = _menu_frames(monkeypatch, fake_time, draw_seconds)
        (start, first_tick), (end, last_tick) = frames[0], frames[-1]
        assert (last_tick - first_tick) / (end - start) == pytest.approx(1 / FRAME_SECONDS)
        # Drawing time comes out of the wait; only an overlong frame delays the next.
        expected = max(FRAME_SECONDS, draw_seconds + MIN_WAIT_SECONDS)
        assert (end - start) / (len(frames) - 1) == pytest.approx(expected)


async def test_progress_waves_keep_their_speed_when_drawing_is_slow(monkeypatch, fake_time) -> None:
    async def run(draw_seconds: float) -> tuple[int, float, float, float]:
        tracker = tracker_mod.ProgressTracker(1, {}, model_names=["model"])
        tracker.register("model")
        tracker.update("model", 6000)
        tracker._entered_alt_screen = True
        tracker._running = True
        deadline = fake_time.now + 20
        frames = 0

        def flush(_frame):
            nonlocal frames
            frames += 1
            fake_time.now += draw_seconds
            tracker._running = fake_time.now < deadline

        async def sleep(delay):
            fake_time.now += delay

        monkeypatch.setattr(tracker, "_flush_frame", flush)
        monkeypatch.setattr(tracker_mod.asyncio, "sleep", sleep)
        await tracker._animate()
        return frames, tracker._wave_phase, tracker._wave_intensity, tracker._phases["model"]

    quick_frames, *quick = await run(0.0)
    slow_frames, *slow = await run(0.3)

    assert slow_frames < quick_frames / 3
    # Travel, height, and the model's own bar all progress alike over the same time.
    assert slow == pytest.approx(quick, rel=0.03)
    assert all(value > 0 for value in slow)
