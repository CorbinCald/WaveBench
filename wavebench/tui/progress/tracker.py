"""``ProgressTracker`` — multi-line animated progress display.

Owns the alternate-screen lifecycle, the per-model row animation, the news
ticker on the summary line, the ``print()`` hook that clears drawn lines
before any user output lands, and the final Run Results box rendered on
``stop()``.

Streaming character counts come in via ``register`` / ``update`` /
``unregister``; parsing-phase state via ``mark_parsing`` / ``finish_parsing``.
The animation loop in ``_animate`` reads that state once per frame (~80 ms);
its waves move by elapsed time, so late or extra frames never change their speed.
"""

from __future__ import annotations

import asyncio
import math
import shutil
import sys
import textwrap
import time
from typing import Any, ClassVar

try:
    import termios
except ImportError:
    termios = None  # type: ignore[assignment]

from wavebench.harness.accounting import (
    Measurement,
    cache_read_ratio,
    estimate_cost,
    settled,
    valid_number,
)
from wavebench.harness.failure import failure_summary
from wavebench.tui import styles as _styles
from wavebench.tui.analytics.cost import compute_cost
from wavebench.tui.clock import FrameClock
from wavebench.tui.progress.wave import (
    BAR_WIDTH,
    _render_pre_wave_bar,
    _render_pulse_bar,
    _title_wave,
    _wave_phase_step,
    render_idle_wave,
)
from wavebench.tui.styles import (
    _SPIN,
    PHASE_GRADIENT,
    S,
    _arrow,
    _box_bot,
    _box_row,
    _box_sep,
    _box_top,
    _dot,
    _fail,
    _ok,
    _rpad,
    _skip,
    _truncate,
    _tw,
    _vlen,
    format_cost,
    format_duration,
)


class ProgressTracker:
    """Multi-line animated progress display with live token bars.

    While active every ``print()`` is intercepted: the drawn progress
    section is cleared first so output never overlaps the animation.

    Models register / unregister themselves and push character-count
    updates; the animation loop renders a green bar for each active
    model plus a summary spinner line at the bottom.
    """

    DEFAULT_AVG_TOKENS = 2000
    HARNESS_SAMPLE_INTERVAL = 0.25
    # Subagent phases that hold one of the lead's parallel slots.
    SUBAGENT_RUNNING = frozenset({"thinking", "streaming", "tools", "linting", "retrying"})
    # A stream that stops producing output this long is shown as idle.
    SUBAGENT_IDLE_SECONDS = 10.0
    # How an agent ended, sized to the fixed slot that otherwise holds its bar.
    SUBAGENT_ENDINGS: ClassVar[dict[str, str]] = {
        "turn_limit": "no turns",
        "time_limit": "timed out",
        "budget_exhausted": "no budget",
        "cancelled": "cancelled",
        "failed": "failed",
        "incomplete": "not done",
        "blocked": "blocked",
        "unknown": "unknown",
        "completed": "unknown",
    }
    SUBAGENT_SLOT = 9

    def __init__(
        self,
        total: int,
        results: dict[str, Any],
        pad: int = 16,
        label: str = "Generating",
        model_names: list | None = None,
        avg_tokens: dict[str, float] | None = None,
        pricing_lookup: dict[str, Any] | None = None,
        model_id_map: dict[str, str] | None = None,
        alt_screen: bool = False,
        progress_unit: str = "tokens",
        prompt: str = "",
    ):
        self._total = total
        self._results = results
        self._label = label
        self._prompt = " ".join(prompt.split())
        self._pad = pad
        self._running = False
        self._task: asyncio.Task | None = None
        self._start = time.monotonic()
        self._is_tty = sys.stdout.isatty()
        self._original_print = None
        self._active: dict[str, dict[str, Any]] = {}
        self._parsing: dict[str, dict[str, Any]] = {}
        self._harness: dict[str, dict[str, Any]] = {}
        self._harness_samples: dict[str, dict[str, Any]] = {}
        # Live subagent rows for the current delegation batch, per lead model.
        self._subagents: dict[str, dict[int, dict[str, Any]]] = {}
        self._phases: dict[str, float] = {}
        # Live throttle/retry state per model. Cleared once the retry's
        # `until` deadline passes; total count survives so the active-row
        # render can show "(2 retries)" cumulatively.
        self._retries: dict[str, dict[str, Any]] = {}
        self._drawn_lines = 0
        self._model_names = model_names or []
        self._avg_tokens = avg_tokens or {}
        self._output_dir: str | None = None
        self._rendered = False
        self._pricing_lookup = pricing_lookup or {}
        self._model_id_map = model_id_map or {}
        self._alt_screen = alt_screen and self._is_tty
        self._progress_unit = progress_unit
        self._entered_alt_screen = False
        self._saved_termios = None
        self._wave_intensity = 0.0
        self._wave_completed_chars = 0
        self._wave_last_chars = 0
        self._wave_rate_time = 0.0
        self._wave_agg_rate = 0.0
        self._wave_phase = 0.0
        self._wave_light: dict = {}
        # News-ticker marquee rendered on the summary line — joined text
        # scrolls once right-to-left, then the strip renders empty.
        self._ticker_text: str = ""
        self._ticker_started_at: float = 0.0
        self._ticker_speed_cps: float = 12.0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def rendered_final(self) -> bool:
        return self._rendered

    def set_output_dir(self, path: str) -> None:
        self._output_dir = path

    def set_ticker(self, messages: list) -> None:
        """Attach a one-pass news-scroll ticker of short plain-text
        messages to the right of the summary spinner line.  Joined with a
        bullet separator and scrolled right-to-left once; after fully
        exiting the left edge the ticker strip renders empty.
        """
        parts = [str(m).strip() for m in messages if m and str(m).strip()]
        if not parts:
            self._ticker_text = ""
            return
        self._ticker_text = "   •   ".join(parts)
        self._ticker_started_at = 0.0

    def _ticker_slice(self, width: int) -> str:
        """Return a *width*-wide slice of the scrolling ticker (plain
        text, no ANSI).  Text enters from the right edge, advances one
        char per (1 / speed) seconds, exits on the left, then blanks.
        """
        if not self._ticker_text or width <= 0:
            return " " * max(0, width)
        if self._ticker_started_at == 0.0:
            self._ticker_started_at = time.monotonic()
        elapsed = time.monotonic() - self._ticker_started_at
        # Left edge of text starts at +width (off-screen right) and
        # decreases linearly with elapsed time.
        offset = width - int(elapsed * self._ticker_speed_cps)
        text_len = len(self._ticker_text)
        if offset <= -text_len:
            return " " * width
        strip = [" "] * width
        for i, ch in enumerate(self._ticker_text):
            col = offset + i
            if 0 <= col < width:
                strip[col] = ch
        return "".join(strip)

    def _model_pricing(self, model_name: str) -> dict[str, Any]:
        """Return the pricing dict for a model, or empty dict."""
        mid = self._model_id_map.get(model_name, "")
        return self._pricing_lookup.get(mid, {})

    def _model_cost(self, model_name: str, info: dict[str, Any]) -> float | None:
        """Compute cost for a completed model result."""
        return compute_cost(info.get("usage", {}), self._model_pricing(model_name))

    def _live_cost_for_active(self, model_name: str, chars: int) -> float | None:
        """Estimate live cost for an in-progress model from streamed chars."""
        if self._progress_unit == "bytes":
            return None
        pricing = self._model_pricing(model_name)
        if not pricing:
            return None
        try:
            cp = float(pricing.get("completion") or 0)
        except (TypeError, ValueError):
            return None
        if cp <= 0:
            return None
        est_tokens = chars / 4
        return est_tokens * cp

    def register(self, model_name: str) -> None:
        """Mark a model as actively streaming."""
        self._active[model_name] = {
            "chars": 0,
            "start": time.monotonic(),
            "last_chars": 0,
            "last_rate_time": 0.0,
            "smoothed_rate": 0.0,
        }
        self._phases[model_name] = 0.0

    def update(self, model_name: str, chars: int) -> None:
        """Update the character count for an active model."""
        if model_name in self._active:
            self._active[model_name]["chars"] = chars

    def unregister(self, model_name: str) -> None:
        """Remove a model from the active set."""
        info = self._active.pop(model_name, None)
        if info:
            self._wave_completed_chars += info.get("chars", 0)
        self._phases.pop(model_name, None)

    def mark_parsing(self, model_name: str) -> None:
        """Move a model into the parsing state (shown in animated section)."""
        last_chars = 0
        if model_name in self._active:
            last_chars = self._active[model_name].get("chars", 0)
        self._parsing[model_name] = {"start": time.monotonic(), "chars": last_chars}

    def set_phase(self, model_name: str, phase: str) -> None:
        if model_name not in self._active:
            self.register(model_name)
        self._parsing[model_name] = {
            "start": time.monotonic(),
            "chars": self._active[model_name].get("chars", 0),
            "label": phase,
        }
        if phase == "finished":
            self.unregister(model_name)
            self.finish_parsing(model_name)
            self._harness_samples.pop(model_name, None)

    def update_harness(self, model_name: str, usage: dict, api_seconds: float) -> None:
        """Publish cumulative usage after a turn, including failed calls and compaction."""
        previous = self._harness.get(model_name, {})
        self._harness[model_name] = {
            "usage": usage,
            "api_s": api_seconds,
            "tool_usage": previous.get("tool_usage", {}),
            "web_search": previous.get("web_search", {}),
            "web_fetch": previous.get("web_fetch", {}),
            "subagents": previous.get("subagents", {}),
        }

    def update_subagent(self, model_name: str, number: int, **fields: Any) -> None:
        """Publish one subagent's live state; its model's agent line lasts for the run."""
        agents = self._subagents.setdefault(model_name, {})
        now = time.monotonic()
        state = agents.setdefault(
            number,
            {
                "label": f"{number:02d}",
                "status": "waiting",
                "turn": 0,
                "max_turns": 0,
                "output_tokens": 0,
                "settled_tokens": 0,
                "active": now,
                "sample_time": now,
                "sample_tokens": 0,
                "rate": None,
            },
        )
        if fields.get("status", state["status"]) != state["status"] or (
            fields.get("output_tokens", 0) > state["output_tokens"]
        ):
            # New output or a phase change is activity; a silent stream turns idle.
            state["active"] = now
        if "turn" in fields and fields["turn"] != state["turn"]:
            # A new request streams from zero; never count the settled turn as a burst.
            state.update(sample_time=now, sample_tokens=0, rate=None)
        state.update(fields)

    def _subagent_counts(self, model_name: str) -> dict[str, int]:
        """A model's agents by state; waiting agents have no slot yet."""
        counts = {"running": 0, "waiting": 0, "done": 0, "attention": 0, "failed": 0}
        for state in self._subagents.get(model_name, {}).values():
            status = state["status"]
            if status == "waiting":
                counts["waiting"] += 1
            elif status in self.SUBAGENT_RUNNING:
                counts["running"] += 1
            elif status == "reported_complete":
                counts["done"] += 1
            elif status in {"incomplete", "blocked", "unknown", "completed"}:
                counts["attention"] += 1
            else:
                counts["failed"] += 1
        return counts

    def update_harness_tools(
        self,
        model_name: str,
        usage: dict,
        *,
        web_search: dict | None = None,
        web_fetch: dict | None = None,
        subagents: dict | None = None,
    ) -> None:
        """Publish completed tool calls immediately, including partial parallel batches."""
        metrics = self._harness.setdefault(model_name, {"usage": {}, "api_s": 0.0})
        metrics["tool_usage"] = usage.copy()
        if web_search is not None:
            metrics["web_search"] = web_search.copy()
        if web_fetch is not None:
            metrics["web_fetch"] = web_fetch.copy()
        if subagents is not None:
            metrics["subagents"] = subagents.copy()

    def note_harness_output(self, name: str, tokens: int) -> None:
        """Count streamed subagent output toward the live rate between lead turns."""
        if name not in self._harness or tokens <= 0:
            return
        sample = self._harness_samples.get(name)
        if sample is None:
            values = self._harness_metrics(name)
            sample = self._harness_samples[name] = {
                "updated": time.monotonic(),
                "output_tokens": 0,
                "published_output_tokens": 0,
                "tokens": values["tokens"],
                "rate": values["rate"],
            }
        sample["output_tokens"] += tokens

    def start_harness_turn(
        self, model_name: str, input_tokens: int, *, model_id: str | None = None
    ) -> None:
        """Reset streaming counters without losing the model's lifetime or wave volume."""
        if model_name not in self._active:
            self.register(model_name)
        active = self._active[model_name]
        self._wave_completed_chars += active["chars"]
        active.update(chars=0, last_chars=0, last_rate_time=0.0, smoothed_rate=0.0)
        metrics = self._harness.setdefault(model_name, {"usage": {}, "api_s": 0.0})
        now = time.monotonic()
        metrics.update(
            turn_start=now,
            input_tokens=input_tokens,
            output_tokens=0,
            current_usage={},
            usage_anchors={},
            model_id=model_id or self._model_id_map.get(model_name, ""),
        )
        if model_name not in self._harness_samples:
            values = self._harness_metrics(model_name)
            self._harness_samples[model_name] = {
                "updated": now,
                "output_tokens": 0,
                "published_output_tokens": 0,
                "tokens": values["tokens"],
                "rate": values["rate"],
            }

    def update_harness_stream(self, name: str, usage: dict, output_tokens: int) -> None:
        """Publish provider snapshots alongside the separately tokenized visible output."""
        metrics = self._harness.get(name)
        if metrics is None or metrics.get("turn_start") is None:
            return
        self._harness_samples[name]["output_tokens"] += output_tokens - metrics["output_tokens"]
        previous = metrics["current_usage"]
        # An intermediate provider snapshot covers output received up to here.
        # Estimate only subsequent output until the next native measurement.
        for key in ("completion_tokens", "total_tokens", "cost"):
            value = usage.get(key)
            old = previous.get(key)
            if key not in metrics["usage_anchors"] or value != old:
                metrics["usage_anchors"][key] = output_tokens
        metrics.update(current_usage=usage, output_tokens=output_tokens)

    def _harness_display_metrics(self, name: str, result: dict | None = None) -> dict:
        """Publish tokens and their interval-average output rate together every 250 ms."""
        values = self._harness_metrics(name, result)
        sample = self._harness_samples.get(name)
        if result is None and sample is not None:
            now = time.monotonic()
            elapsed = now - sample["updated"]
            if elapsed >= self.HARNESS_SAMPLE_INTERVAL:
                output = sample["output_tokens"]
                sample.update(
                    tokens=values["tokens"],
                    rate=max(0, output - sample["published_output_tokens"]) / elapsed
                    if output > 0 or sample["rate"] is not None
                    else None,
                    published_output_tokens=output,
                    updated=now,
                )
            values.update(
                tokens=sample["tokens"],
                rate=sample["rate"],
                rate_estimated=(sample["rate"] or 0) > 0,
            )
        return values

    def _harness_metrics(self, name: str, result: dict | None = None) -> dict:
        """Output tokens and full cost; live token/rate snapshots are applied separately."""
        if result is not None:
            usage = result.get("usage") or {}
            harness = result["harness"]
            api_seconds = (harness.get("timing") or {}).get("api_s", 0)
            turns = usage.get("api_turns", len(harness.get("turns", [])))
            tools = harness.get("tool_usage") or {}
            searches = harness.get("web_search") or {}
            fetches = harness.get("web_fetch") or {}
            agents = harness.get("subagents") or {}
            metrics = {}
        else:
            metrics = self._harness[name]
            usage = metrics["usage"]
            api_seconds = metrics["api_s"]
            turns = usage.get("api_turns", 0)
            tools = metrics.get("tool_usage") or {}
            searches = metrics.get("web_search") or {}
            fetches = metrics.get("web_fetch") or {}
            agents = metrics.get("subagents") or {}
        cache_usages = [usage] if turns else []
        tokens = settled(usage, "completion_tokens", turns)
        completion = usage.get("completion_tokens")
        cost = settled(usage, "cost", turns)
        streaming = metrics.get("turn_start") is not None
        # Completed results use the average over API time. Live interval rates
        # are computed with the shared token snapshot in _harness_display_metrics.
        rate = 0.0 if turns else None
        if result is not None:
            rate = completion / api_seconds if completion is not None and api_seconds > 0 else None
        rate_estimated = False
        if streaming:
            turns += 1
            current = metrics["current_usage"]
            if cache_read_ratio(current) is not None:
                cache_usages.append(current)
            prompt = current.get("prompt_tokens")
            if not valid_number(prompt):
                prompt = metrics["input_tokens"]
            output = current.get("completion_tokens")
            if valid_number(output):
                extra = max(
                    0, metrics["output_tokens"] - metrics["usage_anchors"]["completion_tokens"]
                )
                output += extra
                tokens += Measurement(output, estimated=bool(extra))
            else:
                output = metrics["output_tokens"]
                tokens += Measurement(output, estimated=True)
            current_cost = current.get("cost")
            pricing = self._pricing_lookup.get(metrics["model_id"], {})
            if valid_number(current_cost):
                cost += Measurement(current_cost)
                extra = max(0, metrics["output_tokens"] - metrics["usage_anchors"].get("cost", 0))
                if extra:
                    cost += estimate_cost(0, extra, {**pricing, "prompt": "0", "request": "0"})
            else:
                cost += estimate_cost(prompt, output, pricing)
        # Input estimates must not look like generated output. Before any output
        # or completed call, the display has no output count to publish yet.
        if result is None and not usage.get("api_turns", 0) and tokens.value == 0:
            tokens = Measurement(None)
        return {
            "tokens": tokens,
            "cost": cost,
            "turns": turns,
            "rate": rate,
            "rate_estimated": rate_estimated,
            "cache_rate": cache_read_ratio(*cache_usages),
            "tool_calls": tools.get("calls"),
            "web_searches": searches.get("calls") if searches.get("enabled") else None,
            "web_fetches": fetches.get("calls") if fetches.get("enabled") else None,
            "subagents": agents.get("spawned") if agents.get("enabled") else None,
            "subagents_active": agents.get("active", 0) if result is None else 0,
            # Agents holding a parallel slot; queued agents are active but not running.
            "subagents_running": (
                self._subagent_counts(name)["running"]
                if name in self._subagents
                else agents.get("active", 0)
            )
            if result is None
            else 0,
            "tool_failure_rate": tools["failures"] / tools["calls"] if tools.get("calls") else None,
        }

    @staticmethod
    def _format_harness_cost(cost: Measurement) -> str:
        if cost.value is None or (cost.value == 0 and cost.incomplete):
            return "cost unknown"
        return f"{cost.prefix}{format_cost(cost.value) or '$0.000'}{cost.suffix}"

    def _harness_metric_cells(self, name: str, result: dict | None = None) -> list[str]:
        """Format one snapshot into independently alignable metric cells."""
        values = self._harness_display_metrics(name, result)
        tokens, cost, turns, rate = (values[key] for key in ("tokens", "cost", "turns", "rate"))
        token_s = (
            f"{tokens.prefix}{int(tokens.value):,}{tokens.suffix} tk"
            if tokens.value is not None
            else "tk —"
        )
        rate_s = (
            f"{'~' if values['rate_estimated'] else ''}{rate:,.0f} tk/s"
            if rate is not None
            else "tk/s —"
        )
        cost_s = self._format_harness_cost(cost)
        turn_s = f"{turns} {'turn' if turns == 1 else 'turns'}"
        cache, calls, failures = (
            values[key] for key in ("cache_rate", "tool_calls", "tool_failure_rate")
        )
        cache_s = f"{cache:.1%}" if cache is not None else "—"
        calls_s = f"{calls:,}" if calls is not None else "—"
        failures_s = f"{failures:.1%}" if failures is not None else "—"
        color = S.YEL if failures else S.DIM
        cells = [
            token_s,
            f"{_styles.ACCENT}{rate_s}{S.RST}",
            cost_s,
            f"{S.DIM}{turn_s}{S.RST}",
            f"{S.DIM}cache hit {cache_s}{S.RST}",
            f"{S.DIM}tools used {calls_s}{S.RST}",
            f"{color}tool fail {failures_s}{S.RST}",
        ]
        if values["web_searches"] is not None:
            cells.append(f"{S.DIM}web searches {values['web_searches']:,}{S.RST}")
        if values["web_fetches"] is not None:
            cells.append(f"{S.DIM}page reads {values['web_fetches']:,}{S.RST}")
        if values["subagents"] is not None:
            cells.append(f"{S.DIM}agents {values['subagents']:,}{S.RST}")
        return cells

    def _format_harness_metrics(self, name: str, result: dict | None = None) -> str:
        return " ".join(self._harness_metric_cells(name, result)[:4])

    def _format_harness_tool_metrics(self, name: str, result: dict | None = None) -> str:
        return f" {S.DIM}·{S.RST} ".join(self._harness_metric_cells(name, result)[4:])

    def _harness_column_gap(self, inner_w: int) -> int:
        """Pad dividers on wide terminals; keep all metrics visible on narrow ones."""
        return self._harness_layout(inner_w)[1]

    def _harness_columns(self, inner_w: int) -> list[tuple[str, int]]:
        """Shared column widths keep every model aligned without wrapping."""
        return self._harness_layout(inner_w)[0]

    def _harness_layout(self, inner_w: int) -> tuple[list[tuple[str, int]], int]:
        keys = ["phase", "tokens", "rate", "cost", "turns", "cache", "tools", "fail", "time"]
        if inner_w >= 100:
            widths = [11, 7, 4, 7, 5, 5, 5, 5, 5]
        elif inner_w >= 72:
            widths = [9, 7, 4, 7, 5, 5, 5, 5, 5]
        elif inner_w >= 52:
            widths = [5, 5, 3, 6, 2, 4, 3, 4, 4]
        else:
            keys = ["phase", "tokens", "cost", "time"]
            widths = [5, 6, 7, 5]
        show_searches = any(
            ((result.get("harness") or {}).get("web_search") or {}).get("enabled")
            for result in self._results.values()
        ) or any(
            (metrics.get("web_search") or {}).get("enabled") for metrics in self._harness.values()
        )
        if show_searches:
            index = keys.index("tools") + 1 if "tools" in keys else max(0, len(keys) - 1)
            keys.insert(index, "searches")
            widths.insert(index, 12 if inner_w >= 100 else 3)
            if 52 <= inner_w < 72:
                widths[keys.index("phase")] = 4
                widths[keys.index("time")] = 3
        show_fetches = any(
            ((result.get("harness") or {}).get("web_fetch") or {}).get("enabled")
            for result in self._results.values()
        ) or any(
            (metrics.get("web_fetch") or {}).get("enabled") for metrics in self._harness.values()
        )
        if show_fetches:
            index = keys.index("searches") + 1 if "searches" in keys else len(keys) - 1
            keys.insert(index, "fetches")
            widths.insert(index, 5 if inner_w >= 100 else 3)
            if 52 <= inner_w < 72:
                # Keep the model name, failure rate, and elapsed time at 60 columns.
                widths.pop(keys.index("cache"))
                keys.remove("cache")
        show_agents = any(
            ((result.get("harness") or {}).get("subagents") or {}).get("enabled")
            for result in self._results.values()
        ) or any(
            (metrics.get("subagents") or {}).get("enabled") for metrics in self._harness.values()
        )
        if show_agents:
            anchor = next((key for key in ("fetches", "searches", "tools") if key in keys), None)
            index = keys.index(anchor) + 1 if anchor else max(0, len(keys) - 1)
            keys.insert(index, "agents")
            widths.insert(index, 6 if inner_w >= 100 else 3)
            if 52 <= inner_w < 72 and "cache" in keys:
                widths.pop(keys.index("cache"))
                keys.remove("cache")
        gap = 3 if inner_w >= 108 else 1
        if (show_searches or show_agents) and inner_w >= 100:
            longest_name = max(
                (_vlen(name) for name in [*self._model_names, *self._harness, *self._results]),
                default=5,
            )
            if inner_w - sum(widths) - gap * len(widths) - 2 < longest_name:
                # Give model identities priority over the full search/agent headings.
                for key in ("searches", "agents"):
                    if key in keys:
                        widths[keys.index(key)] = 3
            if gap == 3 and inner_w - sum(widths) - gap * len(widths) - 2 < longest_name:
                # Then over the divider padding, which each added column multiplies.
                gap = 2
        while widths and sum(widths) + gap * len(widths) + 3 > inner_w:
            keys.pop()
            widths.pop()
        name_w = max(1, inner_w - sum(widths) - gap * len(widths) - 2)
        return [("name", name_w), *zip(keys, widths, strict=True)], gap

    def _format_harness_header(self, inner_w: int) -> str:
        labels = {
            "name": "MODEL",
            "phase": "PHASE",
            "tokens": "OUT TK",
            "rate": "TK/S",
            "cost": "COST",
            "turns": "TURNS",
            "cache": "CACHE",
            "tools": "TOOLS",
            "searches": "WEB SEARCHES",
            "fetches": "READS",
            "agents": "AGENTS",
            "fail": "FAIL",
            "time": "TIME",
        }
        short = {
            "tokens": "OUT",
            "rate": "/S",
            "turns": "TN",
            "cache": "HIT%",
            "tools": "USE",
            "searches": "WEB",
            "fetches": "GET",
            "agents": "AGT",
        }
        cells = []
        columns, gap = self._harness_layout(inner_w)
        for key, width in columns:
            label = labels[key]
            if len(label) > width:
                label = short.get(key, label[:width])
            cells.append(f"{label:<{width}}")
        # Headings start where their left-aligned values do.
        separator = {3: " │ ", 2: "│ "}.get(gap, "│")
        return f"{S.DIM}  {separator.join(cells)}{S.RST}"

    @staticmethod
    def _compact_harness_number(
        value: float, width: int, *, prefix: str = "", suffix: str = ""
    ) -> str:
        """Use k/M/B suffixes only when the exact value does not fit its column."""
        exact = f"{prefix}{value:,.0f}{suffix}"
        if len(exact) <= width:
            return exact
        for scale, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "k")):
            if value < scale:
                continue
            for decimals in (1, 0):
                compact = f"{prefix}{value / scale:.{decimals}f}{unit}{suffix}"
                if len(compact) <= width:
                    return compact
        return _truncate(exact, width)

    def _cost_summary(self, *, live: bool = False) -> str:
        names = set(self._results)
        if live:
            names.update(self._harness)
            names.update(self._active)
        amounts = []
        has_harness = False
        for name in sorted(names):
            result = self._results.get(name)
            if (result and result.get("harness")) or (result is None and name in self._harness):
                amounts.append(self._harness_metrics(name, result)["cost"])
                has_harness = True
            else:
                cost = (
                    self._model_cost(name, result)
                    if result is not None
                    else self._live_cost_for_active(name, self._active[name]["chars"])
                )
                amounts.append(Measurement(cost))
        if not amounts:
            return ""
        total = amounts[0]
        for amount in amounts[1:]:
            total += amount
        if has_harness:
            return self._format_harness_cost(total)
        return format_cost(total.value)

    def _format_harness_row(
        self, name: str, inner_w: int, result: dict | None = None, rank: int = 0, tick: int = 0
    ) -> str:
        """One model, phase, and complete set of metrics on a single table row."""
        if result is not None:
            status = result.get("status", "failed")
            symbol = {"success": _ok, "cancelled": _skip}.get(status, _fail)
            if status == "success":
                status = "passed"
            elapsed = result.get("time_s", 0)
        else:
            status = self._parsing.get(name, {}).get("label", "waiting")
            symbol = f"{_styles.ACCENT}{_SPIN[tick % len(_SPIN)]}{S.RST}"
            elapsed = time.monotonic() - self._active.get(name, {}).get("start", self._start)
            retry = self._retries.get(name)
            if retry and retry["until"] > time.monotonic():
                remaining = math.ceil(retry["until"] - time.monotonic())
                status = f"{retry['status']} {retry['attempt']}/{retry['max']} {remaining}s"
        values = self._harness_display_metrics(name, result)
        if (
            result is None
            and status == "building"
            and self._harness[name].get("turn_start") is not None
            and values["tokens"].value is None
            and not self._harness[name]["usage"].get("api_turns", 0)
        ):
            status = "waiting"
        cells = []
        columns, gap = self._harness_layout(inner_w)
        for key, width in columns:
            color = S.DIM
            if key == "name":
                text, color = name, S.BOLD
            elif key == "phase":
                text = status
                color = S.DIM if result is not None else _styles.ACCENT
            elif key in {"tokens", "cost"}:
                measurement = values[key]
                text = "—"
                color = ""
                if measurement.value is not None and not (
                    key == "cost" and measurement.value == 0 and measurement.incomplete
                ):
                    if key == "cost":
                        text = self._format_harness_cost(measurement)
                        if len(text) > width:
                            text = text.replace("$0.", "$.")
                        if len(text) > width and measurement.value < 1000:
                            for precision in (3, 2, 1):
                                text = (
                                    f"{measurement.prefix}${measurement.value:.{precision}g}"
                                    f"{measurement.suffix}"
                                ).replace("$0.", "$.")
                                if len(text) <= width:
                                    break
                            if len(text) > width:
                                amount = f"{measurement.value:.0e}".replace("e-0", "e-")
                                text = f"{measurement.prefix}${amount}{measurement.suffix}"
                    if key == "tokens" or (
                        key == "cost" and len(text) > width and measurement.value >= 1000
                    ):
                        text = self._compact_harness_number(
                            measurement.value,
                            width,
                            prefix=measurement.prefix + ("$" if key == "cost" else ""),
                            suffix=measurement.suffix,
                        )
            elif key in {"rate", "turns", "tools", "searches", "fetches", "agents"}:
                value = values[
                    {
                        "rate": "rate",
                        "turns": "turns",
                        "tools": "tool_calls",
                        "searches": "web_searches",
                        "fetches": "web_fetches",
                        "agents": "subagents",
                    }[key]
                ]
                prefix = "~" if key == "rate" and values["rate_estimated"] else ""
                text = (
                    "—"
                    if value is None
                    else self._compact_harness_number(value, width, prefix=prefix)
                )
                if key == "rate":
                    color = _styles.ACCENT
                elif key == "agents" and values["subagents_active"] and value is not None:
                    # Agents running now over agents spawned so far.
                    live = f"{values['subagents_running']}/{value}"
                    if len(live) <= width:
                        text, color = live, _styles.ACCENT
            elif key in {"cache", "fail"}:
                value = values["cache_rate" if key == "cache" else "tool_failure_rate"]
                text = "—" if value is None else f"{value:.1%}"
                if len(text) > width:
                    text = f"{value:.0%}"
                if key == "fail" and value:
                    color = S.YEL
            else:
                text = format_duration(elapsed)
                if len(text) > width:
                    text = text.replace(" ", "")
                if len(text) > width:
                    text = f"{elapsed:.0f}s" if elapsed < 60 else f"{elapsed / 60:.0f}m"
            text = _truncate(text, width)
            text = f"{text:<{width}}"
            cells.append(f"{color}{text}{S.RST}")
        separator = " " * gap
        return f"{symbol} {separator.join(cells)}"

    def _format_harness_details(
        self, name: str, inner_w: int, result: dict | None = None
    ) -> list[str]:
        """Wrap failure details below the model's metrics."""
        details = []
        if result is not None:
            summary = failure_summary(result)
            if summary:
                details.append(summary)
            agents = (result.get("harness") or {}).get("subagents") or {}
            runs = agents.get("runs") or []
            if runs:
                reported = sum(r.get("status") == "reported_complete" for r in runs)
                details.append(f"Workers: {reported}/{len(runs)} reported complete (self-reported)")
                for run in runs:
                    status = run.get("status", "unknown")
                    errors = (run.get("tool_usage") or {}).get("failures", 0)
                    if status == "reported_complete" and not errors:
                        continue
                    label = (
                        "unknown (legacy)" if status == "completed" else status.replace("_", " ")
                    )
                    detail = run.get("remaining_work") or run.get("error") or ""
                    if isinstance(detail, list):
                        detail = "; ".join(detail)
                    text = f"! {run.get('label', run.get('name', 'worker'))}: {label}; {errors} tool errors"
                    if detail:
                        text += ": " + " ".join(detail.split())[:240]
                    details.append(text)
        return [
            f"{S.DIM}  {line}{S.RST}"
            for detail in details
            for paragraph in detail.splitlines()
            for line in textwrap.wrap(paragraph, max(1, inner_w - 2))
        ]

    @staticmethod
    def _subagent_rate(state: dict) -> float | None:
        """Interval-average output rate for one running agent, refreshed every 250 ms."""
        if state["status"] not in {"thinking", "streaming"}:
            return None
        now = time.monotonic()
        total = state["output_tokens"]
        elapsed = now - state["sample_time"]
        if elapsed >= ProgressTracker.HARNESS_SAMPLE_INTERVAL:
            delta = max(0, total - state["sample_tokens"])
            state["rate"] = delta / elapsed if total > 0 or state["rate"] is not None else None
            state.update(sample_time=now, sample_tokens=total)
        return state["rate"]

    @staticmethod
    def _subagent_name(state: dict) -> str:
        head, _, rest = state["label"].partition("-")
        return rest if head.isdigit() and rest else state["label"]

    def _subagent_chip(
        self, number: int, state: dict, tick: int, name_w: int, *, slot: bool
    ) -> str:
        """One agent at a fixed width: state glyph, name, and a slot for its bar or outcome.

        Every state fills the same width, so neighbours never shift as agents start,
        stall, or finish.
        """
        status = state["status"]
        name = f"{_truncate(self._subagent_name(state), name_w):<{name_w}}"
        used = 0
        if state["max_turns"]:
            # Requests used of the agent's limit, counting the one in progress.
            used = math.ceil(6 * min(state["turn"], state["max_turns"]) / state["max_turns"])
        bar = f"{S.DIM}{'▰' * used}{'▱' * (6 - used)}{S.RST}"
        pad = " " * (self.SUBAGENT_SLOT - 6)
        if status == "waiting":
            glyph, name, tail = f"{S.DIM}○", f"{S.DIM}{name}{S.RST}", bar + pad
        elif status == "reported_complete":
            glyph, name, tail = f"{S.GRN}✓", f"{S.DIM}{name}{S.RST}", bar + pad
            if state.get("tool_failures"):
                label = f"{state['tool_failures']} errors"[: self.SUBAGENT_SLOT]
                glyph, tail = f"{S.YEL}✓", f"{S.YEL}{label:<{self.SUBAGENT_SLOT}}{S.RST}"
        elif status not in self.SUBAGENT_RUNNING:
            ending = self.SUBAGENT_ENDINGS.get(status, status)[: self.SUBAGENT_SLOT]
            glyph, tail = f"{S.RED}✗", f"{S.DIM}{ending}{S.RST}"
            if status in {"incomplete", "blocked", "unknown", "completed"}:
                glyph = f"{S.YEL}!"
            tail += " " * (self.SUBAGENT_SLOT - len(ending))
        elif (
            status == "streaming"
            and (idle := time.monotonic() - state["active"]) >= self.SUBAGENT_IDLE_SECONDS
        ):
            label = f"idle {idle:.0f}s" if idle < 100 else f"idle {idle // 60:.0f}m"
            glyph, tail = f"{S.YEL}●", f"{S.YEL}{label}{S.RST}"
            tail += " " * (self.SUBAGENT_SLOT - len(label))
        else:
            color = _styles.ACCENT if status == "streaming" else S.DIM
            glyph = f"{color}{_SPIN[(tick + number) % len(_SPIN)]}"
            # A theme-tinted track keeps a running bar legible as one shape.
            track = _styles.PHASE_GRADIENT[0] if _styles.PHASE_GRADIENT else S.DIM
            tail = f"{_styles.ACCENT}{'▰' * used}{S.RST}{track}{'▱' * (6 - used)}{S.RST}{pad}"
        return f"{glyph}{S.RST} {name}" + (f" {tail}" if slot else "")

    def _format_subagent_line(self, name: str, inner_w: int, tick: int = 0) -> str | None:
        """A delegating model's agents on one line beneath its row, fitted to the width.

        Agents keep their order and fixed-width slots for the whole run. As width
        shrinks, names shorten, finished and then waiting agents fold into counts, and
        the slots drop; the narrowest form is one glyph per agent, grouped by state,
        with as many counts as fit. A lone running agent adds its output and rate.
        """
        agents = self._subagents.get(name)
        if not agents:
            return None
        prefix = f"{S.DIM}  ╰{S.RST} "
        width = inner_w - 4
        counts = self._subagent_counts(name)
        live = counts["running"] + counts["waiting"] > 0
        for fold_done, fold_waiting, name_w, slot in (
            (False, False, 20, True),
            (False, False, 12, True),
            (True, False, 12, True),
            (True, True, 12, True),
            (True, True, 12, False),
        ):
            shown = [
                (number, state)
                for number, state in sorted(agents.items())
                if not (fold_done and state["status"] == "reported_complete")
                and not (fold_waiting and state["status"] == "waiting")
            ]
            name_w = min(name_w, max((len(self._subagent_name(s)) for _, s in shown), default=0))
            chips = []
            if fold_done and counts["done"]:
                done = f"{counts['done']} reported"
                if not live:
                    done = f"{counts['done']} reported complete"
                chips.append(f"{S.GRN}✓{S.RST} {S.DIM}{done}{S.RST}")
            chips += [self._subagent_chip(n, s, tick, name_w, slot=slot) for n, s in shown]
            if fold_waiting and counts["waiting"]:
                chips.append(f"{S.DIM}○ {counts['waiting']} waiting{S.RST}")
            line = ("   " if slot else "  ").join(chips).rstrip()
            if _vlen(line) > width:
                continue
            if counts["running"] == 1:
                state = next(s for s in agents.values() if s["status"] in self.SUBAGENT_RUNNING)
                tokens = state["settled_tokens"] + state["output_tokens"]
                rate = self._subagent_rate(state)
                parts = [f"{self._compact_harness_number(tokens, 5)} tk"] if tokens else []
                if rate:
                    parts.append(f"~{rate:,.0f} tk/s")
                detail = f"   {S.DIM}{' · '.join(parts)}{S.RST}" if parts else ""
                if detail and _vlen(line + detail) <= width:
                    line += detail
            return prefix + line
        # Narrowest: one glyph per agent, grouped by state like a progress strip.
        marks = (
            [f"{S.GRN}✓"] * counts["done"]
            + [f"{S.YEL}!"] * counts["attention"]
            + [f"{S.RED}✗"] * counts["failed"]
        )
        marks += [
            f"{_styles.ACCENT}{_SPIN[(tick + number) % len(_SPIN)]}"
            for number, state in sorted(agents.items())
            if state["status"] in self.SUBAGENT_RUNNING
        ]
        marks += [f"{S.DIM}○"] * counts["waiting"]
        for keys in (
            ("done", "attention", "running", "waiting", "failed"),
            ("running", "waiting"),
            (),
        ):
            summary = " · ".join(
                f"{counts[key]} {'reported' if key == 'done' else key}"
                for key in keys
                if counts[key]
            )
            if len(marks) + 2 + len(summary) <= width:
                gap = "  " if summary else ""
                return prefix + f"{''.join(marks)}{S.RST}{gap}{S.DIM}{summary}{S.RST}"
        if len(marks) > width:
            marks = [*marks[: max(0, width - 1)], f"{S.DIM}…"]
        return prefix + f"{''.join(marks)}{S.RST}"

    def finish_parsing(self, model_name: str) -> None:
        """Remove a model from the parsing state."""
        self._parsing.pop(model_name, None)

    def note_retry(
        self,
        model_name: str,
        status: int | str,
        attempt: int,
        max_attempts: int,
        wait_s: float,
    ) -> None:
        """Record a transient-failure retry so the active row can surface it.

        ``until`` lets the renderer auto-clear the "throttled" line once
        the backoff sleep has elapsed; ``count`` survives the retry so the
        total appears next to the model name even after recovery.
        """
        prev = self._retries.get(model_name, {})
        self._retries[model_name] = {
            "status": status,
            "attempt": attempt,
            "max": max_attempts,
            "until": time.monotonic() + wait_s,
            "count": prev.get("count", 0) + 1,
        }

    async def start(self) -> None:
        if not self._is_tty:
            return
        if self._alt_screen:
            if termios is not None:
                try:
                    fd = sys.stdin.fileno()
                    self._saved_termios = termios.tcgetattr(fd)
                    new = termios.tcgetattr(fd)
                    new[3] &= ~termios.ECHO
                    termios.tcsetattr(fd, termios.TCSANOW, new)
                except Exception:
                    self._saved_termios = None
            sys.stdout.write("\033[?1049h\033[?25l\033[H")
            sys.stdout.flush()
            self._entered_alt_screen = True
        self._running = True
        self._start = time.monotonic()
        self._install_hook()
        self._task = asyncio.create_task(self._animate())

    def _exit_alt_screen(self) -> None:
        """Leave the alternate screen buffer and restore terminal settings."""
        if not self._entered_alt_screen:
            return
        self._drawn_lines = 0
        self._entered_alt_screen = False
        try:
            sys.stdout.write("\033[?25h\033[?1049l")
            sys.stdout.flush()
        finally:
            if self._saved_termios is not None and termios is not None:
                try:
                    termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, self._saved_termios)
                except Exception:
                    pass
                self._saved_termios = None

    async def stop(self) -> None:
        was_running = self._running
        self._running = False
        try:
            if self._task:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
        finally:
            self._task = None
            try:
                self._exit_alt_screen()
            finally:
                self._uninstall_hook()
        if was_running:
            self._render_final()
            sys.stdout.flush()

    # ── internal rendering ────────────────────────────────────────────────

    @staticmethod
    def _format_bytes(num_bytes: float) -> str:
        """Format byte counts for generated binary outputs."""
        if num_bytes < 1024:
            return f"{int(num_bytes)} B"
        if num_bytes < 1024 * 1024:
            return f"{num_bytes / 1024:.1f} KiB"
        return f"{num_bytes / (1024 * 1024):.1f} MiB"

    @staticmethod
    def _phase_boxes(filled: int) -> str:
        """Render a 5-stage inline progress indicator with uniform color that
        shifts from deep blue → bright neon cyan as more boxes fill."""
        filled = max(0, min(filled, 5))
        color = PHASE_GRADIENT[filled - 1] if filled > 0 else ""
        on = f"{color}{'▪' * filled}{S.RST}" if filled else ""
        off = f"{S.DIM}{'▫' * (5 - filled)}{S.RST}" if filled < 5 else ""
        return f"{on}{off}"

    def _token_boxes(self, model_name: str, chars: int) -> str:
        """Boxes based on token progress: each box = 20% of avg tokens."""
        if self._progress_unit == "bytes":
            pct = min(chars / (64 * 1024), 1.0)
        elif self._progress_unit == "images":
            pct = min(chars, 1.0)
        else:
            avg = self._avg_tokens.get(model_name, self.DEFAULT_AVG_TOKENS)
            est_tokens = chars / 4
            pct = min(est_tokens / max(avg, 1), 1.0)
        filled = int(pct * 5)
        if pct > 0 and filled == 0:
            filled = 1
        return self._phase_boxes(filled)

    def _wave_progress_units(self, progress: float) -> float:
        """Convert a raw progress counter to the tracker's displayed unit."""
        if self._progress_unit in {"bytes", "images"}:
            return progress
        return progress / 4.0

    def _wave_volume_factor(self, gross_progress: float) -> float:
        """Normalize generated volume against this run's expected output.

        A fixed global token threshold kept small benchmarks near their idle
        height for almost the entire run. Per-run scaling gives one model and
        twelve models the same gradual 0→1 energy arc.
        """
        if self._progress_unit == "bytes":
            expected = max(self._total, 1) * 64 * 1024
        elif self._progress_unit == "images":
            expected = max(self._total, 1)
        elif self._model_names:
            expected = sum(
                max(self._avg_tokens.get(name, self.DEFAULT_AVG_TOKENS), 1)
                for name in self._model_names
            )
        else:
            expected = max(self._total, 1) * self.DEFAULT_AVG_TOKENS

        generated = self._wave_progress_units(gross_progress)
        return min(1.0, math.sqrt(max(0.0, generated) / expected))

    @staticmethod
    def _flush_frame(frame: str) -> None:
        """Write a rendered frame to stdout atomically.

        Writes directly to the binary buffer to bypass TextIOWrapper's
        line-buffered flushing, preventing the terminal from rendering
        partial frames between newlines.  Called via ``run_in_executor``
        so that PTY back-pressure blocks the worker thread instead of
        the asyncio event loop.
        """
        data = frame.encode()
        try:
            sys.stdout.flush()
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (AttributeError, OSError):
            sys.stdout.write(frame)
            sys.stdout.flush()

    def _clear_drawn(self) -> None:
        """Erase all previously drawn progress lines."""
        if self._entered_alt_screen:
            sys.stdout.write("\033[H")
            self._drawn_lines = 0
            return
        if self._drawn_lines <= 0:
            return
        if self._drawn_lines > 1:
            sys.stdout.write(f"\033[{self._drawn_lines - 1}A")
        sys.stdout.write("\r\033[J")
        self._drawn_lines = 0

    def _format_prompt(self, inner_w: int) -> str | None:
        """Keep a single-line prompt preview above the live model rows."""
        if not self._prompt:
            return None
        preview = _truncate(self._prompt, max(1, inner_w - 10))
        return f"{S.DIM}{'PROMPT':>8}{S.RST}  {preview}"

    def _format_output_dir(self, inner_w: int) -> str | None:
        if not self._output_dir:
            return None
        out = self._output_dir
        max_path = inner_w - 10
        if len(out) > max_path:
            out = "…" + out[-(max_path - 1) :]
        return f"{S.DIM}{'OUTPUT':>8}  {out}{S.RST}"

    def _format_result_row(self, name: str, info: dict[str, Any], rank: int, inner_w: int) -> str:
        if info.get("harness"):
            return "\n".join(
                [
                    self._format_harness_row(name, inner_w, info, rank),
                    *self._format_harness_details(name, inner_w, info),
                ]
            )
        st = info.get("status", "failed")
        t = format_duration(info.get("time_s", 0))
        cost = self._model_cost(name, info)
        cost_s = f"  {S.HYEL}{format_cost(cost)}{S.RST}" if cost is not None else ""
        retries = info.get("retries") or []
        retry_s = ""
        if retries:
            statuses = sorted({r.get("status", "?") for r in retries})
            status_part = "/".join(str(s) for s in statuses)
            label = f"{len(retries)} retry" if len(retries) == 1 else f"{len(retries)} retries"
            retry_s = f"  {S.YEL}({label} on {status_part}){S.RST}"
        # A truncated result saves and parses like a complete one; without a
        # marker here the only symptom is a file that won't run.
        trunc_s = f"  {S.YEL}⚠ truncated{S.RST}" if info.get("truncated") else ""
        if st == "success":
            sym = _ok
            usage = info.get("usage", {})
            tokens = usage.get("total_tokens")
            audio_bytes = usage.get("audio_bytes")
            image_count = usage.get("image_count")
            fname = info.get("file", "")
            if audio_bytes:
                usage_part = f"  {S.DIM}{self._format_bytes(audio_bytes)}{S.RST}"
            elif image_count:
                label = "image" if image_count == 1 else "images"
                usage_part = f"  {S.DIM}{image_count} {label}{S.RST}"
            elif tokens:
                usage_part = f"  {S.DIM}{tokens:,} tk{S.RST}"
            else:
                usage_part = ""
            outcome = "saved"
            detail = (
                f"{outcome} {_arrow} {S.GRN}{fname}{S.RST}{usage_part}{cost_s}{retry_s}{trunc_s}"
            )
        elif st == "cancelled":
            sym = _skip
            detail = f"{S.DIM}cancelled{S.RST}{retry_s}"
            fname = ""
        else:
            sym = _fail
            err = str(info.get("error") or "")
            err_s = (
                f"  {S.DIM}{_truncate(err, max(12, inner_w - self._pad - 30))}{S.RST}"
                if err
                else ""
            )
            detail = f"{S.RED}failed{S.RST}{err_s}{cost_s}{retry_s}"
            fname = ""
        rank_s = f"{S.DIM}{rank:>2}.{S.RST}"
        content = f"{rank_s} {sym} {_rpad(name, self._pad)}  {detail}"
        if st == "success" and _vlen(content) + 2 + len(t) > inner_w:
            overflow = _vlen(content) + 2 + len(t) - inner_w
            max_fname = max(8, len(fname) - overflow)
            fname = _truncate(fname, max_fname)
            detail = (
                f"{outcome} {_arrow} {S.GRN}{fname}{S.RST}{usage_part}{cost_s}{retry_s}{trunc_s}"
            )
            content = f"{rank_s} {sym} {_rpad(name, self._pad)}  {detail}"
        gap = max(inner_w - _vlen(content) - len(t), 2)
        return f"{content}{' ' * gap}{S.DIM}{t}{S.RST}"

    def _render_final(self) -> None:
        """Render the completed Run Results box (permanent output)."""
        self._clear_drawn()
        w = _tw() - 4
        inner_w = w - 4
        total_time = time.monotonic() - self._start

        buf: list[str] = []
        buf.append(_box_top("Run Results", w))
        od = self._format_output_dir(inner_w)
        if od:
            buf.append(_box_row(od, w))
            buf.append(_box_sep("", w))
        else:
            buf.append(_box_row("", w))

        if any(info.get("harness") for info in self._results.values()):
            buf.append(_box_row(self._format_harness_header(inner_w), w))

        def _rank_key(item: Any) -> Any:
            _, v = item
            order = {"success": 0, "failed": 1, "cancelled": 2}
            return (order.get(v.get("status", "failed"), 3), v.get("time_s", 0))

        for i, (name, info) in enumerate(sorted(self._results.items(), key=_rank_key), 1):
            for row in self._format_result_row(name, info, i, inner_w).splitlines():
                buf.append(_box_row(row, w))

        buf.append(_box_sep("", w))
        ok = sum(1 for v in self._results.values() if v.get("status") == "success")
        fail = sum(1 for v in self._results.values() if v.get("status") == "failed")
        canc = sum(1 for v in self._results.values() if v.get("status") == "cancelled")
        parts: list[str] = []
        if ok:
            parts.append(f"{S.HGRN}{ok} passed{S.RST}")
        if fail:
            parts.append(f"{S.HRED}{fail} failed{S.RST}")
        if canc:
            parts.append(f"{S.DIM}{canc} cancelled{S.RST}")
        parts.append(f"{format_duration(total_time)} total")
        total_cost = self._cost_summary()
        if total_cost:
            parts.append(f"{S.HYEL}{total_cost}{S.RST}")
        sep = f" {_dot} "
        buf.append(_box_row(sep.join(parts), w))
        buf.append(_box_bot(w))

        sys.stdout.write("\n".join(buf) + "\n")
        self._rendered = True

    async def _animate(self) -> None:
        clock = FrameClock()
        try:
            while self._running:
                steps = clock.advance()
                idx = int(clock.tick)
                if self._entered_alt_screen:
                    _clear_seq = "\033[H"
                elif self._drawn_lines > 0:
                    _up = f"\033[{self._drawn_lines - 1}A" if self._drawn_lines > 1 else ""
                    _clear_seq = f"{_up}\r\033[J"
                else:
                    _clear_seq = "\r"
                self._drawn_lines = 0

                term = shutil.get_terminal_size((80, 24))
                w = max(20, min(120, term.columns)) - 4
                inner_w = w - 4
                done = len(self._results)
                elapsed = format_duration(time.monotonic() - self._start)
                frame = _SPIN[idx % len(_SPIN)]

                buf: list[str] = []
                lines = 0

                wave = _title_wave(idx)
                buf.append(_box_top(f"{self._label} \033[22m{wave}", w) + "\033[K\n")
                lines += 1

                prompt = self._format_prompt(inner_w)
                if prompt:
                    buf.append(_box_row(prompt, w) + "\033[K\n")
                    buf.append(_box_sep("", w) + "\033[K\n")
                    lines += 2
                else:
                    buf.append(_box_row("", w) + "\033[K\n")
                    lines += 1

                if self._harness or any(info.get("harness") for info in self._results.values()):
                    buf.append(_box_row(self._format_harness_header(inner_w), w) + "\033[K\n")
                    lines += 1

                _chrome = lines + 3
                max_model_rows = max(1, term.lines - _chrome)
                completed_idx = 0
                model_rows: list[tuple[str, list[str]]] = []
                for name in self._model_names:
                    result = self._results.get(name)
                    harness = name in self._harness or bool(result and result.get("harness"))
                    if result is not None:
                        completed_idx += 1

                    if name in self._results:
                        row = self._format_result_row(
                            name, self._results[name], completed_idx, inner_w
                        )
                    elif harness:
                        row = "\n".join(
                            [
                                self._format_harness_row(name, inner_w, tick=idx),
                                *self._format_harness_details(name, inner_w),
                            ]
                        )
                    elif name in self._parsing:
                        pinfo = self._parsing[name]
                        mel = format_duration(time.monotonic() - pinfo["start"])
                        dots = "·" * (1 + (idx // 4) % 3)
                        boxes = self._token_boxes(name, pinfo.get("chars", 0))
                        row = (
                            f"{boxes}   "
                            f"{_rpad(name, self._pad)}  "
                            f"{S.DIM}{pinfo.get('label', 'parsing')}{dots:<4}"
                            f"  {mel:>7}{S.RST}"
                        )
                    elif name in self._active:
                        ainfo = self._active[name]
                        mel = format_duration(time.monotonic() - ainfo["start"])
                        rinfo = self._retries.get(name)
                        now_t = time.monotonic()
                        if rinfo and rinfo["until"] > now_t:
                            # Throttle override: replace bar/suffix with a
                            # one-line throttle status until the backoff
                            # sleep elapses, then resume the normal render.
                            remain = max(0.0, rinfo["until"] - now_t)
                            boxes = self._token_boxes(name, ainfo.get("chars", 0))
                            suffix = (
                                f"{S.YEL}HTTP {rinfo['status']}{S.RST}  "
                                f"{S.DIM}retry {rinfo['attempt']}/{rinfo['max']}"
                                f" in {remain:.1f}s  {mel:>7}{S.RST}"
                            )
                            row = f"{boxes}   {_rpad(name, self._pad)}  {suffix}"
                        elif ainfo["chars"] == 0:
                            boxes = self._token_boxes(name, 0)
                            dots = "·" * (1 + (idx // 4) % 3)
                            suffix = f"{S.DIM}reasoning{dots:<4} {mel:>7}{S.RST}"
                            pfx = 5 + 3 + self._pad + 2 + 2
                            bw = max(5, min(BAR_WIDTH, inner_w - pfx - _vlen(suffix)))
                            bar = _render_pre_wave_bar(bw, idx)
                            row = f"{boxes}   {_rpad(name, self._pad)}  {bar}  {suffix}"
                        else:
                            now = time.monotonic()
                            dt = now - ainfo["last_rate_time"]
                            if dt >= 0.5:
                                if ainfo["last_rate_time"] == 0.0:
                                    ainfo["last_chars"] = ainfo["chars"]
                                    ainfo["last_rate_time"] = now
                                else:
                                    d_chars = ainfo["chars"] - ainfo["last_chars"]
                                    instant_rate = (
                                        d_chars / dt
                                        if self._progress_unit == "bytes"
                                        else (d_chars / 4) / dt
                                    )
                                    if ainfo["smoothed_rate"] <= 0:
                                        ainfo["smoothed_rate"] = instant_rate
                                    else:
                                        ainfo["smoothed_rate"] = (
                                            0.3 * instant_rate + 0.7 * ainfo["smoothed_rate"]
                                        )
                                    ainfo["last_chars"] = ainfo["chars"]
                                    ainfo["last_rate_time"] = now

                            boxes = self._token_boxes(name, ainfo["chars"])
                            avg_tk = self._avg_tokens.get(name, self.DEFAULT_AVG_TOKENS)
                            model_scale = (
                                64 * 1024 if self._progress_unit == "bytes" else avg_tk * 4
                            )

                            rate = ainfo["smoothed_rate"]
                            rate_scale = 50_000.0 if self._progress_unit == "bytes" else 200.0
                            rf = min(1.0, math.sqrt(max(0.0, rate) / rate_scale))
                            spd = 0.12 + 0.33 * rf
                            self._phases[name] = self._phases.get(name, 0.0) + spd * steps

                            rate_s = ""
                            if self._progress_unit == "bytes":
                                meta = f"{S.DIM}{self._format_bytes(ainfo['chars'])}{S.RST}"
                                if ainfo["smoothed_rate"] > 0:
                                    rate_s = (
                                        f"  {_styles.ACCENT}"
                                        f"{self._format_bytes(ainfo['smoothed_rate'])}/s{S.RST}"
                                    )
                            else:
                                est_tk = ainfo["chars"] // 4
                                meta = f"{S.DIM}~{est_tk:,} tk{S.RST}"
                                if ainfo["smoothed_rate"] > 0:
                                    rate_s = f"  {_styles.ACCENT}{int(ainfo['smoothed_rate']):,} tk/s{S.RST}"
                            live_c = self._live_cost_for_active(name, ainfo["chars"])
                            cost_s = f"  {S.HYEL}{format_cost(live_c)}{S.RST}" if live_c else ""
                            time_s = f"  {S.DIM}{mel}{S.RST}"

                            pfx = 5 + 3 + self._pad + 2 + 2
                            suffix = f"{meta}{rate_s}{cost_s}{time_s}"
                            avail = inner_w - pfx - _vlen(suffix)
                            if avail < 5 and rate_s:
                                rate_s = ""
                                suffix = f"{meta}{cost_s}{time_s}"
                                avail = inner_w - pfx - _vlen(suffix)
                            if avail < 5 and cost_s:
                                cost_s = ""
                                suffix = f"{meta}{time_s}"
                                avail = inner_w - pfx - _vlen(suffix)
                            bw = max(5, min(BAR_WIDTH, avail))

                            bar = _render_pulse_bar(
                                ainfo["chars"], model_scale, idx, self._phases[name], bw
                            )
                            row = f"{boxes}   {_rpad(name, self._pad)}  {bar}  {suffix}"
                    else:
                        boxes = self._phase_boxes(0)
                        row = f"{boxes}   {_rpad(name, self._pad)}  {S.DIM}waiting…{S.RST}"

                    model_rows.append((name, row.splitlines()))

                # Every model's own rows come first; agent lines take the rows left,
                # live delegations before finished ones.
                spare = max_model_rows - sum(len(rows) for _, rows in model_rows)
                delegated = [name for name, _ in model_rows if self._subagents.get(name)]
                live = {
                    name
                    for name in delegated
                    if self._subagent_counts(name)["running"]
                    or self._subagent_counts(name)["waiting"]
                }
                agent_lines = set(sorted(delegated, key=lambda n: n not in live)[: max(0, spare)])
                visible = 0
                hidden = 0
                for position, (name, rows) in enumerate(model_rows):
                    # Leave room for a hidden-model count unless this is the last model.
                    row_budget = max_model_rows - int(position < len(model_rows) - 1)
                    if hidden or visible >= row_budget:
                        hidden += 1
                        continue
                    if name in agent_lines:
                        rows = [*rows, self._format_subagent_line(name, inner_w, idx)]
                    if visible + len(rows) > row_budget:
                        hidden += 1
                        continue
                    for model_row in rows:
                        buf.append(_box_row(model_row, w) + "\033[K\n")
                    lines += len(rows)
                    visible += len(rows)

                if hidden > 0:
                    buf.append(_box_row(f"{S.DIM}+{hidden} more…{S.RST}", w) + "\033[K\n")
                    lines += 1

                buf.append(_box_sep("", w) + "\033[K\n")
                lines += 1

                cost_part = ""
                running_cost = self._cost_summary(live=True)
                if running_cost:
                    cost_part = f" · {S.RST}{S.HYEL}{running_cost}{S.RST}{S.DIM}"

                summary = (
                    f"{_styles.ACCENT_HI}{frame}{S.RST} "
                    f"{self._label}  "
                    f"{S.DIM}{done}/{self._total} complete · "
                    f"{elapsed}{cost_part}{S.RST}"
                )
                if self._ticker_text:
                    inner_w = w - 4
                    gap = 3
                    ticker_w = inner_w - _vlen(summary) - gap
                    if ticker_w > 0:
                        strip = self._ticker_slice(ticker_w)
                        if strip.strip():
                            summary = summary + " " * gap + f"{S.DIM}{strip}{S.RST}"
                buf.append(_box_row(summary, w) + "\033[K\n")
                lines += 1

                buf.append(_box_bot(w) + "\033[K")
                lines += 1

                if self._entered_alt_screen:
                    gross_chars = self._wave_completed_chars + sum(
                        ai["chars"] for ai in self._active.values()
                    )
                    now = time.monotonic()
                    dt = now - self._wave_rate_time
                    if self._wave_rate_time <= 0.0:
                        self._wave_rate_time = now
                        self._wave_last_chars = gross_chars
                    elif dt >= 0.4:
                        delta = gross_chars - self._wave_last_chars
                        instant = self._wave_progress_units(delta) / dt
                        self._wave_agg_rate = 0.12 * instant + 0.88 * self._wave_agg_rate
                        self._wave_last_chars = gross_chars
                        self._wave_rate_time = now
                    if self._progress_unit == "bytes":
                        rate_scale = 50_000.0
                    elif self._progress_unit == "images":
                        rate_scale = 1.0
                    else:
                        rate_scale = 1500.0
                    rate_target = min(
                        1.0,
                        math.sqrt(max(0.0, self._wave_agg_rate) / rate_scale),
                    )
                    volume_factor = self._wave_volume_factor(gross_chars)
                    target = min(1.0, max(rate_target, volume_factor) * 0.6 + volume_factor * 0.4)
                    easing = 1.0 - 0.96**steps
                    self._wave_intensity += (target - self._wave_intensity) * easing

                    wave_spd = _wave_phase_step(self._wave_intensity) * (1.0 + 0.15 * volume_factor)
                    self._wave_phase += wave_spd * steps

                    remaining = max(0, term.lines - lines)
                    if remaining > 0:
                        wave_w = max(10, term.columns - 2)
                        wave_frames = render_idle_wave(
                            clock.tick,
                            wave_w,
                            remaining,
                            self._wave_intensity,
                            wave_phase=self._wave_phase,
                            light_cache=self._wave_light,
                        )
                        for wf in wave_frames:
                            buf.append(f"\n {wf}\033[K")
                    buf.append("\033[J")

                frame = f"\033[?2026h{_clear_seq}" + "".join(buf) + "\033[?2026l"
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._flush_frame, frame)
                self._drawn_lines = lines
                # Wake for the next metric snapshot even between animation frames.
                delay = clock.wait()
                now = time.monotonic()
                for sample in self._harness_samples.values():
                    remaining = sample["updated"] + self.HARNESS_SAMPLE_INTERVAL - now
                    if remaining > 0:
                        delay = min(delay, remaining)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass

    # ── print() hook ──────────────────────────────────────────────────────

    def _install_hook(self) -> None:
        import builtins

        self._original_print = builtins.print
        tracker = self
        original = self._original_print

        def _hooked(*args: Any, **kwargs: Any) -> None:
            if tracker._running:
                tracker._clear_drawn()
            original(*args, **kwargs)

        builtins.print = _hooked  # type: ignore[assignment]

    def _uninstall_hook(self) -> None:
        import builtins

        if self._original_print is not None:
            builtins.print = self._original_print  # type: ignore[assignment]
            self._original_print = None
