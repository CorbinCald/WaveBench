"""CLI entry point.

Parses command-line arguments, loads persistent state (models + config),
dispatches to either ``core.main_async()`` for a benchmark run or the
interactive config menu, and prints lifetime analytics on ``--stats``.
Supports the interactive mode selector (Harness / Text / TTS / Image / config).
"""

import argparse
import asyncio
import atexit
import os
import shutil
import sys
from concurrent.futures import Future, ThreadPoolExecutor

import wavebench.tui.styles as _styles
from wavebench import query_history
from wavebench.api import fetch_top_models, load_api_key
from wavebench.core import main_async
from wavebench.harness.subagents import subagents_status
from wavebench.models import (
    IMAGE_MODEL_MAPPING,
    MODEL_MAPPING,
    TTS_MODEL_MAPPING,
    is_image_model,
    is_tts_model,
)
from wavebench.storage import (
    _history_path,
    load_config,
    load_history,
    load_models,
    save_config,
    save_models,
)
from wavebench.tui.analytics import display_analytics
from wavebench.tui.clock import FrameClock
from wavebench.tui.input import _read_key_timeout, hold_raw
from wavebench.tui.line_editor import _read_line, _TabEscape
from wavebench.tui.menus import run_config_menu
from wavebench.tui.menus.subagents_menu import interactive_subagents
from wavebench.tui.menus.web_search_menu import interactive_web_search
from wavebench.tui.progress import render_idle_wave
from wavebench.tui.styles import (
    CURSOR_SHOW,
    S,
    _banner,
    _box_bot,
    _box_row,
    _box_top,
    _dot,
    _fail,
    _ok,
    _tw,
    _work,
    apply_theme,
    overlay_frame,
)
from wavebench.web_search import search_status

QUERY_HISTORY_FILE = ".benchmark_query_history"


def _query_history_path(mode_name: str = "code") -> str:
    if mode_name == "harness":
        mode_name = "code"
    return os.path.join(os.getcwd(), f"{QUERY_HISTORY_FILE}.{mode_name}.json")


def _query_history_load_path(mode_name: str = "code") -> str:
    if mode_name == "harness":
        mode_name = "code"
    path = _query_history_path(mode_name)
    if os.path.exists(path):
        return path
    mode_path = os.path.join(os.getcwd(), f"{QUERY_HISTORY_FILE}.{mode_name}")
    if os.path.exists(mode_path):
        return mode_path
    if mode_name == "code":
        legacy_path = os.path.join(os.getcwd(), QUERY_HISTORY_FILE)
        if os.path.exists(legacy_path):
            return legacy_path
    return path


def _load_query_history(mode_name: str = "code") -> list[str]:
    return query_history.load(_query_history_load_path(mode_name))


def _save_query_history(query: str, mode_name: str = "code") -> None:
    query_history.save(
        _query_history_path(mode_name), query, source=_query_history_load_path(mode_name)
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Benchmark LLMs via OpenRouter and track analytics.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--prompt", type=str, help="Prompt to send to all models")
    from wavebench.modes import MODES

    parser.add_argument(
        "--mode",
        type=str,
        choices=sorted(MODES.keys()),
        default=None,
        help="Response mode (default: harness; code is a compatibility alias). Modes: "
        + ", ".join(sorted(MODES.keys())),
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="Alias for --mode text (kept for backward compatibility).",
    )
    parser.add_argument("--tts-voice", type=str, default=None, help="Voice for --mode tts")
    parser.add_argument(
        "--tts-format",
        choices=["mp3", "pcm"],
        default=None,
        help="Audio format for --mode tts (default: mp3)",
    )
    parser.add_argument(
        "--tts-speed",
        type=float,
        default=None,
        help="Playback speed multiplier for TTS providers that support it",
    )
    parser.add_argument(
        "--image-aspect-ratio",
        choices=[
            "1:1",
            "2:3",
            "3:2",
            "3:4",
            "4:3",
            "4:5",
            "5:4",
            "9:16",
            "16:9",
            "21:9",
        ],
        default=None,
        help="Aspect ratio for --mode image (default display: 1:1; implies custom settings)",
    )
    parser.add_argument(
        "--image-size",
        choices=["1K", "2K", "4K"],
        default=None,
        help="Image size for --mode image (default display: 1K; implies custom settings)",
    )
    parser.add_argument("--stats", action="store_true", help="Show lifetime analytics and exit")
    parser.add_argument("--clear-history", action="store_true", help="Reset analytics history")
    parser.add_argument(
        "--config",
        "--models",
        action="store_true",
        dest="config",
        help="Open the configuration menu (models & settings)",
    )
    parser.add_argument(
        "--open",
        "--auto-open",
        dest="auto_open",
        choices=["off", "incremental", "after_all"],
        default=None,
        help=(
            "Harness scheduling/presentation: incremental, after_all, or off (headless validation); TTS/image use run viewers"
        ),
    )
    parser.add_argument(
        "--auto-install",
        action="store_true",
        default=None,
        help="Install harness requirements.txt PyPI wheels in each model's isolated workspace",
    )
    parser.add_argument(
        "--web-search",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable Brave search and source-page reading for Harness agents for this run",
    )
    parser.add_argument(
        "--setup-web-search",
        action="store_true",
        help="Interactively configure and test Brave web search, then exit",
    )
    parser.add_argument(
        "--subagents",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable parallel subagents for Harness agents for this run",
    )
    parser.add_argument(
        "--agent-cap",
        type=int,
        default=None,
        metavar="N",
        help="Total subagents each Harness model may spawn this run (implies --subagents)",
    )
    parser.add_argument(
        "--orchestrator-model",
        metavar="ID",
        help="Orchestrator model ID when subagents are enabled",
    )
    parser.add_argument(
        "--subagent-model", metavar="ID", help="Subagent model ID when subagents are enabled"
    )
    args = parser.parse_args()
    if args.mode == "code":
        args.mode = "harness"
    if args.agent_cap is not None and args.agent_cap < 1:
        parser.error("--agent-cap must be at least 1")

    # ── Stats-only mode ────────────────────────────────────────────────────
    if args.stats:
        cfg = load_config()
        apply_theme(cfg.get("theme", "default"))
        print()
        print(_banner("WAVEBENCH"))
        history = load_history()
        display_analytics(history, compact=False, sort_by=cfg.get("analytics_sort", "runs"))
        print()
        return

    # ── Clear history ──────────────────────────────────────────────────────
    if args.clear_history:
        path = _history_path()
        if os.path.exists(path):
            try:
                os.replace(path, path + ".bak")
            except OSError as exc:
                print(f"\n  {_fail} Could not clear history: {exc}\n")
                return
            kept = os.path.basename(path) + ".bak"
            print(f"\n  {_ok} History cleared. {S.DIM}(previous history kept as {kept}){S.RST}\n")
        else:
            print(f"\n  {S.DIM}No history to clear.{S.RST}\n")
        return

    if args.setup_web_search:
        config = load_config()
        apply_theme(config.get("theme", "default"))
        updated = interactive_web_search(config)
        if updated is not None:
            save_config(updated)
            print(f"Web search: {search_status(updated)}")
        return

    # ── API key ────────────────────────────────────────────────────────────
    api_key = load_api_key()
    if not api_key:
        print(f"\n  {_fail} {S.BOLD}OPENROUTER_API_KEY{S.RST} not set.")
        print("     Set via environment variable or .env file.\n")
        sys.exit(1)

    # ── Pre-fetch models in background ────────────────────────────────────
    _executor = ThreadPoolExecutor(max_workers=1)
    # Keep this at least as high as MODEL_MENU_LIMIT; the UI applies its own cap.
    models_future: Future = _executor.submit(fetch_top_models, api_key, 200)

    # ── Load persisted state ─────────────────────────────────────────────
    selected_models = load_models()
    config = load_config()
    apply_theme(config.get("theme", "default"))

    def _search_status() -> str:
        effective = dict(config)
        if args.web_search is not None:
            effective["web_search"] = "on" if args.web_search else "off"
        return search_status(effective)

    def _subagents_status() -> str:
        effective = dict(config)
        if args.subagents is not None:
            effective["subagents"] = "on" if args.subagents else "off"
        if args.agent_cap is not None:
            effective["harness"] = {**(config.get("harness") or {}), "subagent_cap": args.agent_cap}
            if args.subagents is None:
                effective["subagents"] = "on"
        return subagents_status(effective)

    def _resolve_models_future() -> tuple:
        """Block on the background fetch and return (available, pricing)."""
        if not models_future.done():
            print(f"  {_work} {S.DIM}Fetching models from OpenRouter…{S.RST}")
            sys.stdout.flush()
        try:
            return models_future.result(timeout=30)
        except Exception:
            return [], {}

    if sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()

    if args.config:
        print()
        print(_banner("WAVEBENCH"))
        print()
        new_models, new_config = run_config_menu(
            api_key,
            current_mapping=selected_models,
            current_config=config,
            prefetched=_resolve_models_future(),
        )
        if new_models is None:
            print(f"  {S.DIM}Cancelled.{S.RST}\n")
            return
        selected_models = new_models
        config = new_config
        save_models(selected_models)
        save_config(config)
        apply_theme(config.get("theme", "default"))

    # ── Interactive prompt ─────────────────────────────────────────────────
    if not args.prompt:
        mode_from_cli = args.mode is not None or args.text

        def _mode_menu_rows() -> list[str]:
            active = selected_models if selected_models is not None else MODEL_MAPPING
            w = _tw() - 4
            row = (
                f"{_styles.ACCENT_HI}[1]{S.RST} Harness  "
                f"{_styles.ACCENT}[2]{S.RST} Text  "
                f"{_styles.ACCENT}[3]{S.RST} TTS  "
                f"{_styles.ACCENT}[4]{S.RST} Image"
                f"  {_dot}  "
                f"{S.DIM}{len(active)} models{S.RST}  "
                f"{_styles.ACCENT}[c]{S.RST} config"
            )
            agents = "On" if _subagents_status() != "Off" else "Off"
            title = f"Select Mode · Web search: {_search_status()} [w] · Subagents: {agents} [s]"
            return [_box_top(_styles._truncate(title, w - 6), w), _box_row(row, w), _box_bot(w)]

        def _print_mode_menu() -> None:
            print("\n".join(_mode_menu_rows()))

        def _model_summary_rows() -> list[str]:
            w = _tw() - 4
            return [
                _box_top(
                    _styles._truncate(
                        f"{len(active)} Models"
                        + (
                            f" · Web search: {_search_status()} · Subagents: {_subagents_status()}"
                            if mode_name == "harness"
                            else ""
                        ),
                        w - 6,
                    ),
                    w,
                ),
                _box_row(_styles._truncate(summary, max(1, w - 4)), w),
                _box_bot(w),
            ]

        def _refresh_header() -> None:
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
            print()
            print(_banner("WAVEBENCH"))
            print()

        _PROMPT_ROW = 9
        _wave_clock = FrameClock()
        _wave_light: dict = {}
        _idle_size = shutil.get_terminal_size((80, 24))
        _selecting_mode = not mode_from_cli

        def _wave_idle() -> bool:
            nonlocal _idle_size
            _wave_clock.advance()
            term = shutil.get_terminal_size((80, 24))
            resized = term != _idle_size
            if resized:
                # Resizing can reflow old wave rows above the drawing region
                # and move the prompt cursor. Rebuild the screen at its fixed
                # coordinates before saving a cursor for the next overlay.
                panel = _mode_menu_rows() if _selecting_mode else _model_summary_rows()
                header = ["", *_banner("WAVEBENCH").split("\n"), "", *panel]
                body = "\033[2J\033[H" + "\r\n".join(header)
                body += f"\033[{_PROMPT_ROW};1H"
                if _selecting_mode:
                    body += mode_prompt
                sys.stdout.write(
                    _styles.SYNC_BEGIN + _styles.CURSOR_HIDE + body + CURSOR_SHOW + _styles.SYNC_END
                )
                sys.stdout.flush()
                _idle_size = term
            _wt = _PROMPT_ROW + 1
            _wh = term.lines - _wt
            _ww = term.columns - 2
            if _wh >= 3 and _ww >= 10:
                _wf = render_idle_wave(_wave_clock.tick, _ww, _wh, light_cache=_wave_light)
                _buf = [f"\x1b[{_wt + _i};2H{_rs}" for _i, _rs in enumerate(_wf)]
                # The frame is far bigger than one PTY write, so the terminal
                # would otherwise repaint mid-stream and stamp its block cursor
                # onto a random wave cell.  See ``overlay_frame``.
                sys.stdout.write(overlay_frame("".join(_buf)))
                sys.stdout.flush()
            # The editor owns the text buffer and can restore it after a full
            # redraw, including a cursor positioned in the middle of the text.
            return resized

        def _restore_cursor() -> None:
            """Undo a wave frame's cursor hide if we die between hide and show.

            The pair is emitted in a single write, so only an exception or a
            signal landing inside that write can split them — rare, but it
            would leave the user's shell with no cursor after we exit.
            """
            if sys.stdout.isatty():
                sys.stdout.write(CURSOR_SHOW)
                sys.stdout.flush()

        atexit.register(_restore_cursor)

        _refresh_header()

        while True:
            mode_name = args.mode or ("text" if args.text else "harness")

            # ── Mode selection (skip if --mode/--text was passed on CLI) ────
            if not mode_from_cli:
                _selecting_mode = True
                _print_mode_menu()
                mode_prompt = f"  {S.DIM}mode{S.RST} {_styles.ACCENT_HI}›{S.RST} "
                sys.stdout.write(mode_prompt)
                sys.stdout.write("\x1b7")
                sys.stdout.flush()

                mode_done = False
                while not mode_done:
                    # Hold raw mode across the whole poll loop.  Flipping it
                    # per call — the old behaviour — discarded keys typed
                    # between polls (``tty.setraw`` defaults to TCSAFLUSH),
                    # stalled each poll on the draining wave frame (TCSADRAIN)
                    # and let kernel ECHO paint stray characters mid-frame.
                    # Keys are *acted on* after release so normal cooked-mode
                    # output rules ("\n" implies "\r") apply below.
                    with hold_raw():
                        while True:
                            key = _read_key_timeout(_wave_clock.wait())
                            if key is None:
                                _wave_idle()
                            elif key in (
                                "tab",
                                "escape",
                                "ctrl-c",
                                "c",
                                "w",
                                "s",
                                "1",
                                "2",
                                "3",
                                "4",
                            ):
                                break
                            # Any other key is not a menu choice: keep the
                            # wave rolling instead of flashing it clear.

                    # Erase the wave and park the cursor back at the prompt.
                    sys.stdout.write(f"\x1b[{_PROMPT_ROW + 1};1H\x1b[J\x1b8")
                    sys.stdout.flush()

                    if key in ("tab", "escape"):
                        sys.stdout.write("\n")
                        return
                    if key == "ctrl-c":
                        print(f"\n  {S.DIM}Interrupted.{S.RST}\n")
                        return
                    if key in ("c", "w", "s"):
                        sys.stdout.write(key + "\n")
                        if key == "w":
                            new_m = selected_models
                            new_c = interactive_web_search(config)
                        elif key == "s":
                            new_m = selected_models
                            new_c = interactive_subagents(config)
                        else:
                            new_m, new_c = run_config_menu(
                                api_key,
                                current_mapping=selected_models,
                                current_config=config,
                                prefetched=_resolve_models_future(),
                            )
                        if new_c is not None:
                            selected_models = new_m
                            config = new_c
                            if key == "w":
                                args.web_search = None
                            if key == "s":
                                args.subagents = None
                                args.agent_cap = None
                                args.orchestrator_model = None
                                args.subagent_model = None
                            if selected_models is not None:
                                save_models(selected_models)
                            save_config(config)
                            apply_theme(config.get("theme", "default"))
                        _refresh_header()
                        _print_mode_menu()
                        mode_prompt = f"  {S.DIM}mode{S.RST} {_styles.ACCENT_HI}›{S.RST} "
                        sys.stdout.write(mode_prompt)
                        sys.stdout.write("\x1b7")
                        sys.stdout.flush()
                        continue
                    if key == "2":
                        sys.stdout.write("2\n")
                        mode_name = "text"
                        mode_done = True
                    elif key == "3":
                        sys.stdout.write("3\n")
                        mode_name = "tts"
                        mode_done = True
                    elif key == "4":
                        sys.stdout.write("4\n")
                        mode_name = "image"
                        mode_done = True
                    elif key == "1":
                        sys.stdout.write("1\n")
                        mode_name = "harness"
                        mode_done = True
                sys.stdout.write("\033[4A\r\033[J")
                sys.stdout.flush()

            explicit_image_ids = set(config.get("image_model_ids") or [])
            if mode_name == "tts":
                if selected_models is None:
                    active = TTS_MODEL_MAPPING
                else:
                    active = {n: m for n, m in selected_models.items() if is_tts_model(m)}
                    if not active:
                        active = TTS_MODEL_MAPPING
            elif mode_name == "image":
                if selected_models is None:
                    active = IMAGE_MODEL_MAPPING
                else:
                    active = {
                        n: m
                        for n, m in selected_models.items()
                        if m in explicit_image_ids or is_image_model(m)
                    }
                    if not active:
                        active = IMAGE_MODEL_MAPPING
            else:
                if selected_models is None:
                    active = MODEL_MAPPING
                else:
                    active = {
                        n: m
                        for n, m in selected_models.items()
                        if not is_tts_model(m)
                        and m not in explicit_image_ids
                        and not is_image_model(m)
                    }
                    if not active:
                        active = MODEL_MAPPING
            names = list(active.keys())
            summary = ", ".join(names[:6])
            if len(names) > 6:
                summary += f", … (+{len(names) - 6})"
            _selecting_mode = False
            print("\n".join(_model_summary_rows()))

            # ── Prompt input ──────────────────────────────────────────
            try:
                history_entries = _load_query_history(mode_name)

                rl_prompt = f"  {_styles.ACCENT_HI}›{S.RST} "
                user_prompt = _read_line(rl_prompt, history=history_entries, on_idle=_wave_idle)
                sys.stdout.write(f"\x1b[{_PROMPT_ROW + 1};1H\x1b[J")
                sys.stdout.flush()

                if not user_prompt.strip():
                    _refresh_header()
                    continue
                _save_query_history(user_prompt, mode_name)
            except _TabEscape:
                sys.stdout.write(f"\x1b[{_PROMPT_ROW + 1};1H\x1b[J")
                sys.stdout.flush()
                if mode_from_cli:
                    return
                _refresh_header()
                continue
            except (KeyboardInterrupt, EOFError):
                sys.stdout.write(f"\x1b[{_PROMPT_ROW + 1};1H\x1b[J")
                sys.stdout.flush()
                print(f"  {S.DIM}Interrupted.{S.RST}\n")
                return
            args.prompt = user_prompt.strip()
            args.mode = mode_name
            args.text = mode_name == "text"
            break
    else:
        print()

    _, run_pricing = _resolve_models_future()
    try:
        asyncio.run(
            main_async(
                args,
                api_key,
                model_mapping=selected_models,
                config=config,
                pricing_lookup=run_pricing,
            )
        )
    except KeyboardInterrupt:
        print(f"\n\n  {S.DIM}Interrupted.{S.RST}\n")


if __name__ == "__main__":
    main()
