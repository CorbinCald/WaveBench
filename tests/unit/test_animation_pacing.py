"""Animation speed must follow the clock, not how quickly frames are drawn.

The waves once moved a fixed step per frame, so they slowed down whenever the
machine was busy. How often frames are drawn is a separate choice, limited by
what they cost. These tests run on a fake clock and never wait for real time.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from wavebench import __main__ as main_mod
from wavebench.tui import clock as clock_mod
from wavebench.tui.clock import (
    FRAME_SECONDS,
    MAX_DRAW_SHARE,
    MAX_STEP_SECONDS,
    MIN_WAIT_SECONDS,
    TICK_SECONDS,
    FrameClock,
)
from wavebench.tui.progress import tracker as tracker_mod


@pytest.fixture
def fake_time(monkeypatch) -> SimpleNamespace:
    current = SimpleNamespace(now=100.0, cpu=5.0)
    monkeypatch.setattr(clock_mod.time, "monotonic", lambda: current.now)
    monkeypatch.setattr(clock_mod.time, "thread_time", lambda: current.cpu)
    monkeypatch.delenv("SSH_TTY", raising=False)
    return current


@pytest.mark.parametrize("frame_seconds", [0.02, FRAME_SECONDS, 0.31])
def test_clock_covers_the_same_distance_at_any_frame_rate(fake_time, frame_seconds) -> None:
    clock = FrameClock()
    frames = round(10 / frame_seconds)
    steps = 0.0
    for _ in range(frames):
        fake_time.now += frame_seconds
        steps += clock.advance()

    assert clock.tick == pytest.approx(frames * frame_seconds / TICK_SECONDS)
    assert steps == pytest.approx(clock.tick)


def test_clock_carries_on_after_a_pause_instead_of_leaping_ahead(fake_time) -> None:
    clock = FrameClock()
    fake_time.now += 600
    assert clock.advance() == pytest.approx(MAX_STEP_SECONDS / TICK_SECONDS)
    fake_time.now += TICK_SECONDS
    assert clock.advance() == pytest.approx(1)


def test_clock_counts_drawing_time_but_always_leaves_a_gap(fake_time) -> None:
    clock = FrameClock()
    clock.advance()
    assert clock.wait() == pytest.approx(FRAME_SECONDS)
    fake_time.now += 0.01
    assert clock.wait() == pytest.approx(FRAME_SECONDS - 0.01)
    fake_time.now += 1
    assert clock.wait() == MIN_WAIT_SECONDS


def _settled_frame_time(fake_time, clock: FrameClock, elapsed: float, cpu: float) -> float:
    """Draw frames that take *elapsed* seconds, *cpu* of them working, until the pace settles."""
    for _ in range(100):
        started = fake_time.now
        clock.advance()
        fake_time.now += elapsed
        fake_time.cpu += cpu
        fake_time.now += clock.wait()
        fake_time.cpu += 1  # Work between frames is not drawing, so it must not count.
        clock.wait()
    return fake_time.now - started


@pytest.mark.parametrize(
    ("cpu", "expected"),
    [(0.002, FRAME_SECONDS), (0.012, 0.012 / MAX_DRAW_SHARE), (0.05, TICK_SECONDS)],
)
def test_costly_frames_are_drawn_less_often(fake_time, cpu, expected) -> None:
    """Drawing stays within its share of a core until that would cost a frame per tick."""
    assert _settled_frame_time(fake_time, FrameClock(), cpu, cpu) == pytest.approx(
        expected, rel=0.01
    )


def test_a_busy_machine_does_not_make_frames_count_as_costly(fake_time) -> None:
    """Waiting for a free core takes time but no CPU, so the wave can stay smooth."""
    assert _settled_frame_time(fake_time, FrameClock(), 0.013, 0.004) == pytest.approx(
        FRAME_SECONDS
    )


def test_one_long_interruption_does_not_hold_back_later_frames(fake_time) -> None:
    clock = FrameClock()
    clock.advance()
    fake_time.cpu += 60
    clock.wait()
    clock.advance()
    assert clock.wait() == pytest.approx(FRAME_SECONDS)


@pytest.mark.parametrize(
    ("terminal", "expected"), [("/dev/pts/3", TICK_SECONDS), ("/dev/pts/9", FRAME_SECONDS)]
)
def test_plain_ssh_terminals_are_sent_fewer_whole_frames(
    fake_time, monkeypatch, terminal, expected
) -> None:
    """A pane in tmux or Herdr inherits SSH_TTY but is a different terminal."""
    monkeypatch.setenv("SSH_TTY", "/dev/pts/3")
    monkeypatch.setattr(clock_mod.os, "ttyname", lambda _fd: terminal)
    assert FrameClock().wait() == pytest.approx(expected)


def _assert_light_is_shared(caches: list) -> None:
    """Without one lasting cache, each extra frame would cost far more to draw."""
    assert isinstance(caches[0], dict)
    assert all(cache is caches[0] for cache in caches)


def _menu_frames(monkeypatch, fake_time, draw_seconds: float) -> list[tuple[float, float]]:
    """Leave the real mode menu idle for five seconds; return each frame's time and tick."""
    frames: list[tuple[float, float]] = []
    lights = []
    deadline = fake_time.now + 5

    def draw(tick, _width, height, *, light_cache):
        frames.append((fake_time.now, tick))
        lights.append(light_cache)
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
    _assert_light_is_shared(lights)
    return frames


def test_idle_menu_wave_keeps_its_speed_when_drawing_is_slow(
    monkeypatch, tmp_state_dir, fake_time
) -> None:
    for draw_seconds in (0.0, 0.03, 0.2):
        frames = _menu_frames(monkeypatch, fake_time, draw_seconds)
        (start, first_tick), (end, last_tick) = frames[0], frames[-1]
        assert (last_tick - first_tick) / (end - start) == pytest.approx(1 / TICK_SECONDS)
        # Drawing time comes out of the wait; only an overlong frame delays the next.
        expected = max(FRAME_SECONDS, draw_seconds + MIN_WAIT_SECONDS)
        assert (end - start) / (len(frames) - 1) == pytest.approx(expected)


async def test_progress_waves_keep_their_speed_when_drawing_is_slow(monkeypatch, fake_time) -> None:
    lights = []

    def draw(_tick, _width, height, _intensity, *, wave_phase, light_cache):
        lights.append(light_cache)
        return [""] * height

    monkeypatch.setattr(tracker_mod, "render_idle_wave", draw)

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
    _assert_light_is_shared(lights)
    slow_frames, *slow = await run(0.3)

    assert quick_frames == pytest.approx(20 / FRAME_SECONDS, rel=0.02)
    assert slow_frames < quick_frames / 3
    # Travel, height, and the model's own bar all progress alike over the same time.
    assert slow == pytest.approx(quick, rel=0.03)
    assert all(value > 0 for value in slow)
