"""Exercise the Settings speed cycle across saves and reloads."""

import sys

from wavebench import storage
from wavebench.tui.menus import config_menu


def test_tts_speed_cycles_in_fine_steps_near_normal(tmp_state_dir, monkeypatch):
    monkeypatch.setattr(config_menu, "_HAS_TTY", True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    # From Models, wrap to Settings and step up past Auto-install and Image settings.
    speeds = (1.05, 1.1, 1.15, 1.2, 1.25, 1.5, 2.0, 0.5, 0.75, 0.8, 0.85, 0.9, 0.95, 1.0)
    keys = iter(["left", "up", "up", "up", "space", "enter"] * len(speeds))
    monkeypatch.setattr(config_menu, "_read_key_or_resize", lambda *_: next(keys))
    assert storage.load_config()["tts_speed"] == 1.0
    for expected in speeds:
        current = storage.load_config()
        _, updated = config_menu.interactive_config_menu([], {"Fixture": "test/model"}, current)
        storage.save_config(updated)
        assert storage.load_config()["tts_speed"] == expected
