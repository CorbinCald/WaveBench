"""Braille wave math — pure rendering functions.

Four kinds of animated braille waves are produced here:

  - ``_title_wave`` — short compact wave for the "Generating" box title.
  - ``_render_pulse_bar`` — token-progress bar that fills as output streams;
    scroll speed is driven by *phase* (accumulated externally) so it tracks
    throughput. Falls back to ``_render_pre_wave_bar`` for empty space.
  - ``_render_pre_wave_bar`` — short reasoning-state wave (1–3 dots high)
    shown before the first completion token arrives.
  - ``render_idle_wave`` — sculpted full-width ocean used on the idle menu
    background; *intensity* (0.0–1.0) controls amplitude, speed, and color.
    A continuous body of water carries a deforming caustic tessellation and
    fine CRT phosphor texture, with distant swells moving at their own pace.

Every wave here is hue-locked: a single theme color varied in lightness only.
Wave height is carried by the braille glyph, depth and progress by brightness,
so a wave never changes hue mid-gradient. Two things break that if reintroduced
— adding equal amounts to R/G/B (washes toward white/grey) and keying color off
the quantised height *level* (bands adjacent cells instead of blending them).

No I/O, and no frame depends on an earlier one — just functions that map (tick,
width, height, intensity) to strings. A caller may keep the light computed for one
frame to draw the next one faster. The module is consumed by ``tracker`` (for live
rendering) and directly by ``__main__`` (for the idle-menu background).
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from itertools import pairwise

from wavebench.tui import styles as _styles
from wavebench.tui.styles import (
    _NO_COLOR,
    TITLE_WAVE_GRADIENT,
    S,
)

BAR_WIDTH = 20

# Darkest shade a bar wave is allowed to fade to, as a position along the
# theme's lightness ramp. Braille glyphs only light ~1/3 of a cell, so a bar
# that fades all the way to the ramp's floor reads as unlit rather than dim.
BAR_SHADE_FLOOR = 0.18

_WAVE_CHARS: list = [
    ["⠀"],  # 0: empty
    ["⡀", "⢀"],  # 1: single bottom dot
    ["⣀"],  # 2: full bottom row
    ["⣄", "⣠"],  # 3: bottom row + half of row 3
    ["⣤"],  # 4: bottom 2 rows
    ["⣦", "⣴"],  # 5: bottom 2 rows + half of row 2
    ["⣶"],  # 6: bottom 3 rows
    ["⣷", "⣾"],  # 7: bottom 3 rows + half of top
    ["⣿"],  # 8: full block
]


def _blend_color(
    start: tuple[int, int, int], end: tuple[int, int, int], amount: float
) -> tuple[int, int, int]:
    amount = max(0.0, min(1.0, amount))
    return tuple(round(a + (b - a) * amount) for a, b in zip(start, end, strict=True))


def _scale_color(color: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    """Change brightness with one shared gain so bright caustics retain their hue."""
    amount = max(0.0, min(amount, 255 / max(max(color), 1)))
    return tuple(round(channel * amount) for channel in color)


def _color_code(color: tuple[int, int, int]) -> str:
    return _styles.color_code(color)


def _bar_shade(index: int, crest: int, span: int, tick: int) -> str:
    """Colour one character of a bar wave from the theme's lightness ramp.

    Brightness peaks at *crest* — the wave's leading edge — and falls off with
    distance over *span* characters, so the generated section and the trailing
    pre-wave form a single continuous gradient rather than two palettes meeting
    at a seam. Both ramp endpoints share the theme hue, so only lightness moves.
    """
    # Reach spans the whole bar so the ramp never flattens out into a run of
    # identical cells — every cell sits at its own point on the gradient.
    reach = max(span, 4.0)
    nearness = max(0.0, 1.0 - abs(index - crest) / reach)
    shade = BAR_SHADE_FLOOR + (1.0 - BAR_SHADE_FLOOR) * nearness
    shade *= 0.94 + 0.06 * math.sin(tick * 0.06 - index * 0.22)
    dim, bright = _styles.WAVE_SHADES
    return _color_code(_blend_color(dim, bright, shade))


def _title_wave(tick: int, width: int = 5) -> str:
    """Animated braille wave for the 'Generating' box title."""
    parts: list[str] = []
    prev_level = -1
    for i in range(width):
        # A broad arc reads more like a rolling swell than a tiny sawtooth in
        # the five-character title. Keep the full height range, but spread the
        # rise over more cells so adjacent glyphs change gradually.
        val = math.sin(tick * 0.13 - i * 0.48) * 0.44 + 0.5
        level = max(1, min(8, round(val * 8)))
        pool = _WAVE_CHARS[level]
        ch = pool[(i + tick) % len(pool)]
        if not _NO_COLOR and level != prev_level:
            if prev_level >= 0:
                parts.append(S.RST)
            parts.append(TITLE_WAVE_GRADIENT[level])
            prev_level = level
        parts.append(ch)
    if not _NO_COLOR and prev_level >= 0:
        parts.append(S.RST)
    return "".join(parts)


def _render_pulse_bar(
    chars: int, scale: float, tick: int, phase: float = 0.0, bar_width: int = BAR_WIDTH
) -> str:
    """Animated braille wave progress bar.

    Height builds from the bottom row of each braille cell upward
    following a sine wave that scrolls right.  *phase* is accumulated
    externally (driven by token rate) so scroll speed tracks throughput.
    Amplitude scales with token progress so the wave grows as output fills.

    Colour is a single-hue lightness ramp peaking at the leading edge and
    continuing unbroken into the trailing pre-wave, so the whole bar reads as
    one gradient. Wave *height* is carried by the glyph alone, never by hue.
    """
    ratio = min(chars / max(scale, 1), 1.0)
    filled = round(ratio * bar_width)
    empty = bar_width - filled

    t = tick * 0.008
    bandwidth = 0.44
    amplitude = (0.35 + 0.65 * ratio) * (0.92 + 0.08 * math.sin(t * 1.7 + 2.0))
    parts: list[str] = []
    crest = filled - 1
    prev_color: str | None = None

    for i in range(filled):
        w = math.sin(i * bandwidth - phase)
        w2 = math.sin(i * bandwidth * 1.55 - phase * 0.58 + 1.2) * 0.16
        val = max(0.0, min(1.0, (w + w2) * 0.48 + 0.5)) * amplitude
        val = max(0.12, val)

        level = max(1, min(8, round(val * 8)))
        if empty:
            # Ease the tall generated wave into the low trailing swell. The
            # old three-cell crest boost ended in a sheer 5-dot cliff. This
            # smoothstep taper keeps the progress edge distinct through color
            # while making its silhouette continuous.
            edge_distance = filled - i
            tall_weight = min(1.0, edge_distance / 5.0)
            tall_weight = tall_weight * tall_weight * (3.0 - 2.0 * tall_weight)
            trailing_level = _pre_wave_level(i, tick)
            level = round(trailing_level + (level - trailing_level) * tall_weight)

        pool = _WAVE_CHARS[level]
        ch = pool[(i + tick) % len(pool)]

        if not _NO_COLOR:
            color = _bar_shade(i, crest, bar_width, tick)
            if color != prev_color:
                parts.append(color)
                prev_color = color
        parts.append(ch)

    if filled and not _NO_COLOR:
        parts.append(S.RST)

    if empty > 0:
        parts.append(_render_pre_wave_bar(empty, tick, crest=-1, span=bar_width, offset=filled))

    return "".join(parts)


def _pre_wave_level(index: int, tick: int) -> int:
    """Return the gently rolling 1–3 dot height of the reasoning swell."""
    phase = tick * 0.085
    w = math.sin(index * 0.43 - phase)
    w2 = math.sin(index * 0.76 - phase * 0.62 + 1.3) * 0.18
    val = max(0.0, min(1.0, (w + w2) * 0.48 + 0.5))
    return max(1, min(3, round(val * 3)))


def _render_pre_wave_bar(
    width: int, tick: int, crest: int = 0, span: int | None = None, offset: int = 0
) -> str:
    """Mini braille wave shown during pre-generation 'reasoning' state.

    Same wave style as the main progress bar but constrained to 1-3 dots high.
    Colour comes from the shared single-hue ramp in :func:`_bar_shade`, so a
    standalone reasoning bar (*crest* 0) fades brightest-to-dimmest left to
    right, while the trailing section of a progress bar continues that bar's
    gradient — *offset* shifts it into the parent bar's coordinate space and
    *crest* points back at the leading edge just behind it.
    """
    parts: list[str] = []
    span = width if span is None else span
    prev_color: str | None = None

    for i in range(width):
        index = offset + i
        level = _pre_wave_level(index, tick)

        pool = _WAVE_CHARS[level]
        ch = pool[(index + tick) % len(pool)]

        if _NO_COLOR:
            parts.append(ch)
            continue

        color = _bar_shade(index, offset + crest, span, tick)
        if color != prev_color:
            parts.append(color)
            prev_color = color
        parts.append(ch)

    if not _NO_COLOR:
        parts.append(S.RST)
    return "".join(parts)


def _shape_wave(value: float, stokes: float, crest_exp: float, limiter: float) -> float:
    """Give a swell mild asymmetry while keeping its crests rounded."""
    value += stokes * value * value
    if value > 0:
        value = value**crest_exp
        return value / (1.0 + limiter * value)
    return -(abs(value) ** 1.12)


_IDLE_PHASE_STEP = 0.80
_ACTIVE_PHASE_STEP = 1.70


def _wave_phase_step(intensity: float) -> float:
    """Return the per-frame travel speed for the full-screen ocean.

    The resting wave should still read as moving water, while generated output
    steadily adds momentum. Keeping this interpolation beside the surface math
    ensures the idle menu and the in-progress screen share the same motion
    range.
    """
    intensity = max(0.0, min(1.0, intensity))
    return _IDLE_PHASE_STEP + (_ACTIVE_PHASE_STEP - _IDLE_PHASE_STEP) * intensity


def _crest_harmonics(phase: float, intensity: float) -> float:
    """Narrow each peak and lean its leading face over a broad trough."""
    return -(0.075 + 0.040 * intensity) * math.cos(phase * 2.0) - (
        0.030 + 0.015 * intensity
    ) * math.sin(phase * 2.0)


def _crest_ripple(nx: float, crest_phase: float, phase: float, amp: float, damping: float) -> float:
    """Carry small crossing ripples along a crest at its layer's travel speed."""
    crest = 0.5 + 0.5 * math.sin(crest_phase)
    ripple = 0.65 * math.sin(nx * 57.3 - phase * 0.39 + 1.2) + 0.35 * math.sin(
        nx * 91.7 - phase * 0.61 + 2.8
    )
    return ripple * min(1.2, amp * 0.14) * damping * (0.30 + 0.70 * crest * crest)


def _idle_wave_surfaces(
    tick: int,
    width: int,
    height: int,
    intensity: float,
    wave_phase: float | None,
) -> tuple[list[float], list[float], list[float]]:
    """Build wave surfaces on a grid of braille dot columns and rows."""
    if width <= 0 or height <= 0:
        return [], [], []

    intensity = max(0.0, min(1.0, intensity))
    total_sp = height * 4

    # Braille cells are sampled at 2-by-4 dots. On an unusually tall/narrow
    # terminal, damp the amplitude so the same curve cannot become a wall.
    aspect_damping = min(1.0, width / max(total_sp * 2.2, 1.0))
    # Start with a low, quick swell, then spend most of the available vertical
    # range on generated energy. The linear ramp is deliberately easy to read
    # while ProgressTracker smooths the intensity from frame to frame.
    amp_scale = 0.075 + 0.210 * intensity
    amp_breath = 0.025 + 0.085 * intensity
    amp = total_sp * amp_scale * aspect_damping * (1.0 + amp_breath * math.sin(tick * 0.019 + 1.0))

    center_norm = 0.72 - 0.16 * intensity
    center_sway = 0.045 + 0.130 * intensity
    center = total_sp * center_norm + amp * center_sway * math.sin(tick * 0.024)
    depth_gap = total_sp * (0.075 + 0.025 * intensity)

    if wave_phase is None:
        wave_phase = tick * _wave_phase_step(intensity)

    stokes = 0.018 + 0.080 * intensity
    crest_exp = 1.03 + 0.15 * intensity
    limiter = 0.32 - 0.035 * intensity

    far: list[float] = []
    middle: list[float] = []
    foreground: list[float] = []
    for col in range(width):
        nx = col / max(width - 1, 1)

        far_phase = nx * 12.2 - wave_phase * 0.038 + 0.8
        far_height = (
            0.72 * math.sin(far_phase)
            + _crest_harmonics(far_phase, intensity)
            + (0.065 + 0.025 * intensity) * math.sin(nx * 22.0 - wave_phase * 0.052 + 2.4)
            + (0.010 + 0.020 * intensity) * math.sin(nx * 34.0 - wave_phase * 0.068 + 0.3)
        )
        far_height = _shape_wave(
            far_height,
            stokes * 0.20,
            1.015 + 0.050 * intensity,
            limiter + 0.16,
        )
        far.append(
            center
            - depth_gap * 2.0
            - far_height * amp * 0.34
            - _crest_ripple(nx, far_phase, wave_phase * 0.44 + 12.0, amp * 0.34, aspect_damping)
        )

        middle_phase = nx * 11.2 - wave_phase * 0.061 + 0.3
        middle_height = (
            0.68 * math.sin(middle_phase)
            + _crest_harmonics(middle_phase, intensity)
            + (0.045 + 0.070 * intensity) * math.sin(nx * 20.4 - wave_phase * 0.084 + 2.0)
            + (0.010 + 0.035 * intensity) * math.sin(nx * 32.0 - wave_phase * 0.108 + 3.4)
        )
        middle_height = _shape_wave(
            middle_height,
            stokes * 0.50,
            1.025 + 0.090 * intensity,
            limiter + 0.08,
        )
        middle.append(
            center
            - depth_gap
            - middle_height * amp * 0.62
            - _crest_ripple(nx, middle_phase, wave_phase * 0.71 + 6.0, amp * 0.62, aspect_damping)
        )

        foreground_phase = nx * 10.2 - wave_phase * 0.086
        foreground_height = (
            0.64 * math.sin(foreground_phase)
            + _crest_harmonics(foreground_phase, intensity)
            + (0.050 + 0.080 * intensity) * math.sin(nx * 18.8 - wave_phase * 0.116 + 1.7)
            + (0.012 + 0.040 * intensity) * math.sin(nx * 29.0 - wave_phase * 0.148 + 3.1)
        )
        foreground_height = _shape_wave(
            foreground_height,
            stokes,
            crest_exp,
            limiter,
        )
        foreground.append(
            center
            - foreground_height * amp
            - _crest_ripple(nx, foreground_phase, wave_phase, amp, aspect_damping)
        )

    return far, middle, foreground


_BRAILLE_DOT_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)
_BRAILLE_GLYPHS = tuple(chr(0x2800 + mask) for mask in range(256))


def _dot_rows(ys: list[float], limit: int) -> list[int]:
    """Number the first dot row whose centers are at or below each height.

    Rows above the screen all become -1, and rows below it *limit*.
    """
    rows = [math.ceil(y - 0.5) for y in ys]
    if min(rows) < -1 or max(rows) > limit:
        rows = [min(max(row, -1), limit) for row in rows]
    return rows


_DotTables = tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], tuple[int, ...]]


def _dot_tables(height: int) -> _DotTables:
    """Build lookups from a dot row to the dots it selects in a character.

    For the left and then the right dot column: every dot from that row down,
    and then only the dot in that row. Skip the first ``(height - row) * 4``
    entries to look up character row *row*. Index -1, which stands for anything
    above the screen, wraps around to the last entry.
    """
    dots = height * 4
    return (
        (0x47,) * dots + (0x47, 0x46, 0x44, 0x40) + (0x00,) * dots + (0x47,),
        (0xB8,) * dots + (0xB8, 0xB0, 0xA0, 0x80) + (0x00,) * dots + (0xB8,),
        (0x00,) * dots + (0x01, 0x02, 0x04, 0x40) + (0x00,) * (dots + 1),
        (0x00,) * dots + (0x08, 0x10, 0x20, 0x80) + (0x00,) * (dots + 1),
    )


# Depth ramp for the three ocean layers, as a fraction of the active colour.
# Every layer is the same colour scaled down, so depth reads as lightness only.
# Both rear layers stay below the foreground surface highlight, preserving the
# front-to-back depth cue even where deep foreground water is darker.
_FAR_DEPTH = 0.38
_MIDDLE_DEPTH = 0.62
# The foreground gradient combines distance below its local surface with a
# smaller absolute top-to-bottom falloff. Broad color bands keep each frame
# compact for a PTY; the dot geometry supplies the finer texture.
_DEPTH_BANDS = 12
_SURFACE_SHADE = 1.08
_DEEP_SHADE = 0.38
_SCREEN_DEPTH_FALLOFF = 0.16
_SURFACE_RIM_DOTS = 1.0
_BACKGROUND_EFFECT_PADDING = 1.5
# The first and last dots in a character are three dot intervals apart.
_WAVE_CLEARANCE_DOTS = 3.0


def _wave_clearance_surface(surface: list[float]) -> list[float]:
    """Clip rear water along a parallel contour, clear of the nearer glyphs.

    The rise across either half of a character also needs clearance. Keeping
    one continuous offset avoids snapping the cutout to whole character rows.
    """
    rise = max(
        (abs(left - right) for left, right in zip(surface[::2], surface[1::2], strict=True)),
        default=0.0,
    )
    clearance = _WAVE_CLEARANCE_DOTS + rise + 1e-6
    return [y - clearance for y in surface]


_PhosphorLimits = tuple[tuple[float, ...], ...]
# Position in tile units, and the ambient light of the facet around it.
_CausticSite = tuple[float, float, float]
_CausticEdge = tuple[float, float, float]
# Always-lit dots, then (dot, limit, x, y) for each that a highlight can light.
_FacetTexture = tuple[int, tuple[tuple[int, float, float, float], ...]]
# The three closest sites, then their squared distances.
_NearestSites = tuple[_CausticSite, _CausticSite, _CausticSite, float, float, float]
# Visit likely winners first, so the search rejects the rest with one comparison.
_NEAREST_FIRST = ((0, 0), (-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1))
# Keep the light falloff one dot wide, even as the facets grow with the terminal.
_CAUSTIC_FALLOFF_DOTS = 1.0
# A highlight lights dots within its falloff, and a character's outermost dots
# sit half a column and one and a half rows from its center.
_CAUSTIC_REACH_DOTS = _CAUSTIC_FALLOFF_DOTS + math.hypot(0.5, 1.5) + 1e-6
# Samples sway off the character grid by this much, along sines this steep.
_FIELD_SWAY = 0.10
_FIELD_SLOPE = _FIELD_SWAY * 3.1
_FIELD_STRETCH = math.hypot(1.0, _FIELD_SLOPE)
# Low-contrast shades let refracted light blend into the surrounding water.
_CAUSTIC_LIGHTING = (0.62, 0.67, 0.72, 0.77, 0.82)
_LAYER_LIGHTING = (
    _CAUSTIC_LIGHTING,
    (0.62, 0.70, 0.78),
    (0.64, 0.69, 0.74),
)
# A faint crest glow eases into the material over one and a half character
# rows. Extra shades are only needed in this narrow transition.
_CREST_LIGHTING_GAIN = 0.06
_CREST_FADE_DOTS = 6.0
_LAYER_SHADES = tuple(
    (*levels, *(levels[0] + _CREST_LIGHTING_GAIN * step / 3 for step in range(1, 4)))
    for levels in _LAYER_LIGHTING
)
# Shade indices from dark to bright, and the levels halfway between neighbors.
_SHADE_ORDER = tuple(
    tuple(sorted(range(len(shades)), key=shades.__getitem__)) for shades in _LAYER_SHADES
)
_SHADE_MIDPOINTS = tuple(
    tuple((shades[a] + shades[b]) / 2 for a, b in pairwise(order))
    for shades, order in zip(_LAYER_SHADES, _SHADE_ORDER, strict=True)
)
# Reuse a color run when its RGB channels are within 4/255 of the next shade.
# This keeps the fine gradient affordable without discarding visible contrast.
_COLOR_RUN_TOLERANCE = 4
# Color escape, its RGB value, and how far a run may drift from it.
_WaterShade = tuple[str, tuple[int, int, int], int]
# The light drifts far more slowly than the crests travel: a fraction of a dot
# per step. Frames within one step share it, so drawing more of them costs only
# their outlines and shading.
_LIGHT_PHASE_STEP = _IDLE_PHASE_STEP


def _depth_edges(bands: int) -> tuple[float, ...]:
    """Depths, as a fraction of the water column, where a smooth ramp changes band."""
    steps = bands - 1
    return tuple(
        0.5 - math.sin(math.asin(1.0 - 2.0 * (band + 0.5) / steps) / 3.0) for band in range(steps)
    )


# Distant water uses a shorter ramp across its visible depth. Coarser bands keep
# narrow strips economical to send over a PTY.
_DEPTH_EDGES = _depth_edges(_DEPTH_BANDS)
_REAR_DEPTH_EDGES = _depth_edges(3)


def _water_shade(color: tuple[int, int, int], shade: float) -> _WaterShade:
    """Build one truecolor water shade and the color drift a run may hide."""
    rgb = _scale_color(color, shade)
    # Dim water needs finer color changes to retain its faint caustics.
    tolerance = min(_COLOR_RUN_TOLERANCE, 1) if max(rgb) < 64 else _COLOR_RUN_TOLERANCE
    return _color_code(rgb), rgb, tolerance


def _caustic_grid(
    width: int, height: int, phase: float, layer_index: int = 0
) -> tuple[float, int, list[tuple[_CausticSite, ...]]]:
    """Build an undulating Voronoi tessellation in braille-dot coordinates.

    Light gathers along the boundaries of these irregular cells, like the
    network of caustics on a pool floor. Sites move continuously in two axes;
    their slow deformation is driven by the same accumulated phase as the
    surface. Cache each tile's neighbors once, outside the rendering loop.
    """
    # Distant facets look smaller and catch less light. Lower dot coverage
    # keeps the layers distinct even when a 256-color terminal maps their
    # brightness to the same palette entry. The nearest material is unchanged.
    cell_size = max(8.0, width / 10.0 * (1.0 - 0.14 * layer_index))
    ambient = 0.28 - 0.04 * layer_index
    columns = math.ceil(width / cell_size) + 1
    rows = math.ceil(height / cell_size) + 1
    time = phase * 0.026
    sites: dict[tuple[int, int], _CausticSite] = {}
    for y in range(-1, rows + 1):
        for x in range(-1, columns + 1):
            seed = x * 127.1 + y * 311.7
            sites[x, y] = (
                x + 0.5 + 0.34 * math.sin(seed + time),
                y + 0.5 + 0.34 * math.sin(seed * 1.37 - time * 0.83),
                ambient + 0.04 * math.sin(seed * 0.7 + time * 0.4),
            )
    neighbors = [
        tuple(sites[x + dx, y + dy] for dx, dy in _NEAREST_FIRST)
        for y in range(rows)
        for x in range(columns)
    ]
    return 1.0 / cell_size, columns, neighbors


def _nearest_sites(sites: tuple[_CausticSite, ...], x: float, y: float) -> _NearestSites:
    """Return the three closest sites and their squared distances, nearest first."""
    first = second = third = sites[0]
    d1 = d2 = d3 = math.inf
    for site in sites:
        dx = x - site[0]
        dy = y - site[1]
        distance = dx * dx + dy * dy
        if distance < d3:
            if distance < d1:
                first, second, third = site, first, second
                d1, d2, d3 = distance, d1, d2
            elif distance < d2:
                second, third = site, second
                d2, d3 = distance, d2
            else:
                third, d3 = site, distance
    return first, second, third, d1, d2, d3


def _quiet_columns(nearest: _NearestSites, x: float, y: float, scale: float) -> int:
    """Count the characters, from this one rightward, that no highlight can reach.

    Every one of them has this facet's ambient texture, so none needs its own
    search. The nearest boundary is followed exactly: it only matters while the
    row runs toward it. The rest are at least half the difference between the
    first and third site distances away, and moving the sample shrinks that by
    at most the distance moved.
    """
    first, second, _third, d1, d2, d3 = nearest
    slack = (math.sqrt(d3) - math.sqrt(d1)) * 0.5 - _CAUSTIC_REACH_DOTS * scale
    if slack <= 0:
        return 0
    dx, dy = first[0] - second[0], first[1] - second[1]
    length = math.hypot(dx, dy)
    dx /= length
    dy = abs(dy) / length
    # The dots of a character spread further vertically than horizontally.
    reach = (_CAUSTIC_FALLOFF_DOTS + 0.5 * abs(dx) + 1.5 * dy + 1e-6) * scale
    room = (d2 - d1) / (2 * length) - reach
    if room <= 0:
        return 0
    # Stop at the tile's edge too: the next tile searches different sites.
    tile_y = y % 1.0
    travel = min(slack / _FIELD_STRETCH, 1.0 - x % 1.0, min(tile_y, 1.0 - tile_y) / _FIELD_SLOPE)
    approach = dy * _FIELD_SLOPE - dx
    if approach > 0:
        travel = min(travel, room / approach)
    return 1 + int(travel / (2 * scale) - 1e-9)


def _caustic_edges(nearest: _NearestSites, scale: float) -> tuple[_CausticEdge, _CausticEdge]:
    """Find the two closest cell boundaries and their per-dot distance steps.

    A boundary is the bisector between two sites. Computing its equation once
    per character lets all eight dots share the expensive neighbor search,
    while still sampling thin highlights at the terminal's full resolution.
    """
    first, second, third, d1, d2, d3 = nearest
    ax, ay = first[0] - second[0], first[1] - second[1]
    bx, by = first[0] - third[0], first[1] - third[1]
    a, b = math.hypot(ax, ay), math.hypot(bx, by)
    return (
        (ax * scale / a, ay * scale / a, (d2 - d1) / (2 * a)),
        (bx * scale / b, by * scale / b, (d3 - d1) / (2 * b)),
    )


# Ordered phosphor coverage. The texture stays anchored to the screen, while
# the caustic field moves through it; changing the dither each frame flickers.
_PHOSPHOR = (
    (0.03, 0.53, 0.16, 0.66),
    (0.78, 0.28, 0.91, 0.41),
    (0.22, 0.72, 0.09, 0.59),
    (0.97, 0.47, 0.84, 0.34),
)


def _phosphor_limits(ambient: float, falloff: float, caustic_gain: float = 0.40) -> _PhosphorLimits:
    """Precompute how close each dot must be to a caustic to light up.

    Invert the highlight falloff once per facet instead of evaluating it at
    every dot. The last dot row carries a faint, stationary CRT scanline.
    """
    limits: list[tuple[float, ...]] = []
    for row, thresholds in enumerate(_PHOSPHOR):
        scanline = 0.86 if row == 3 else 1.0
        distances: list[float] = []
        for threshold in thresholds:
            light = (threshold / scanline - ambient) / caustic_gain
            if light < 0:
                distances.append(math.inf)
            else:
                distances.append(falloff * (1.0 - math.sqrt(light)))
        limits.append(tuple(distances))
    return tuple(limits)


def _facet_textures(limits: _PhosphorLimits) -> tuple[_FacetTexture, _FacetTexture]:
    """Split one facet's dots, for even and odd characters, by how they light up.

    Some dots are ambient water and always lit; others need a highlight within
    their limit. The rest can never light, so open water need not test them.
    """
    textures: list[_FacetTexture] = []
    for column in (0, 2):
        ambient = 0
        focused: list[tuple[int, float, float, float]] = []
        for subcol in range(2):
            for subrow in range(4):
                limit = limits[subrow][column + subcol]
                if limit == math.inf:
                    ambient |= _BRAILLE_DOT_BITS[subrow][subcol]
                elif limit > 0:
                    bit = _BRAILLE_DOT_BITS[subrow][subcol]
                    focused.append((bit, limit, subcol - 0.5, subrow - 1.5))
        textures.append((ambient, tuple(focused)))
    return textures[0], textures[1]


def _open_water_rows(
    waterline: list[int], focus: tuple[list[int], list[int]] | None, height: int
) -> tuple[list[int], list[int]]:
    """Find, per character column, the rows no silhouette touches: [start, end).

    Every dot there belongs to this layer, and highlights may light all of them:
    the rows are below the surface rim and inside a rear layer's *focus*.
    """
    if focus is None:
        starts = [max(rows) // 4 + 1 for rows in zip(waterline[::2], waterline[1::2], strict=True)]
        return starts, [height] * len(starts)
    tops, bottoms = focus
    return (
        [(max(rows) + 3) // 4 for rows in zip(tops[::2], tops[1::2], strict=True)],
        [min(rows) // 4 for rows in zip(bottoms[::2], bottoms[1::2], strict=True)],
    )


def _character_heights(surface: list[float]) -> list[float]:
    """Average each character's two dot columns."""
    return [(a + b) * 0.5 for a, b in zip(surface[::2], surface[1::2], strict=True)]


# Dots lit by ambient light, dots only a highlight lights, and its strength.
_LightSample = tuple[int, int, float]


class _WaterLight:
    """The texture and highlights inside one wave, looked up only where it shows.

    Nothing here depends on the outlines, so it can outlive a single frame.
    """

    def __init__(self, width: int, height: int, phase: float, index: int) -> None:
        self.key = (width, height, phase)
        self.highlight_gain = 0.40 - 0.08 * index
        self.scale, self.tile_columns, self.tiles = _caustic_grid(
            width * 2, height * 4, phase, index
        )
        self.xs = [(col * 2 + 1) * self.scale for col in range(width)]
        self.ys = [(row * 4 + 2) * self.scale for row in range(height)]
        self.x_sways = [_FIELD_SWAY * math.sin(y * 3.7 + phase * 0.013) for y in self.ys]
        self.y_sways = [_FIELD_SWAY * math.sin(x * 3.1 - phase * 0.018) for x in self.xs]
        # Ambient light alone decides a facet's texture within one layer.
        self.facets: dict[float, tuple[_PhosphorLimits, _FacetTexture, _FacetTexture]] = {}
        # One sample per character, filled in as frames need them.
        self.rows: list[list[_LightSample | None]] = [[None] * width for _ in range(height)]

    def sample(self, row: int, col: int) -> _LightSample:
        """Look up the light at a character, and along any quiet stretch it starts."""
        x = self.xs[col] + self.x_sways[row]
        y = self.ys[row] + self.y_sways[col]
        nearest = _nearest_sites(self.tiles[int(y) * self.tile_columns + int(x)], x, y)
        ambient = nearest[0][2]
        facet = self.facets.get(ambient)
        if facet is None:
            limits = _phosphor_limits(
                ambient, _CAUSTIC_FALLOFF_DOTS * self.scale, self.highlight_gain
            )
            facet = self.facets[ambient] = (limits, *_facet_textures(limits))
        limits = facet[0]
        ambient_dots, focused = facet[1 + col % 2]

        cells = self.rows[row]
        quiet = min(_quiet_columns(nearest, x, y, self.scale), len(cells) - col)
        if quiet:
            light: _LightSample = (ambient_dots, 0, 0.0)
            neighbor: _LightSample = (facet[2 - col % 2][0], 0, 0.0)
            cells[col : col + quiet] = ([light, neighbor] * quiet)[:quiet]
            return light

        (ax, ay, a), (bx, by, b) = _caustic_edges(nearest, self.scale)
        highlights = 0
        for bit, limit, dx, dy in focused:
            if -limit < a + ax * dx + ay * dy < limit or -limit < b + bx * dx + by * dy < limit:
                highlights |= bit
        strength = max(0.0, 1.0 - min(a, b) / (1.5 * _CAUSTIC_FALLOFF_DOTS * self.scale))
        light = cells[col] = (
            ambient_dots,
            highlights,
            strength * strength * (3.0 - 2.0 * strength),
        )
        return light


class _WaterLayer:
    """One wave of a single frame: its outline, the light inside it, and its shades."""

    def __init__(
        self,
        index: int,
        surface: list[float],
        occluder: list[float] | None,
        clipping: list[float] | None,
        brightness: float,
        light: _WaterLight,
        height: int,
    ) -> None:
        self.index = index
        self.brightness = brightness
        self.light = light
        self.shades = _LAYER_SHADES[index]
        self.shade_order = _SHADE_ORDER[index]
        self.shade_midpoints = _SHADE_MIDPOINTS[index]
        self.lighting_steps = len(_LAYER_LIGHTING[index]) - 1
        self.depth_edges = _DEPTH_EDGES if occluder is None else _REAR_DEPTH_EDGES
        self.deep_shade = _DEEP_SHADE if occluder is None else 0.60

        self.surface_ys = _character_heights(surface)
        self.occluder_ys = None if occluder is None else _character_heights(occluder)
        # Depth shading spans the water visible between this surface and the next.
        self.water_depths = [
            max(min(height * 4, floor) - surface_y, 4.0)
            for floor, surface_y in zip(
                self.occluder_ys or [math.inf] * len(self.surface_ys), self.surface_ys, strict=True
            )
        ]
        # From here on, outlines are whole dot rows. A nearer wave hides the rear
        # water from its cutoff down, and highlights keep clear of both edges.
        dots = height * 4
        self.waterline = _dot_rows(surface, dots)
        self.cutoff: list[int] | None = None
        self.focus: tuple[list[int], list[int]] | None = None
        if clipping is not None:
            padding = _BACKGROUND_EFFECT_PADDING
            self.cutoff = _dot_rows(clipping, dots)
            self.focus = (
                _dot_rows([y + _SURFACE_RIM_DOTS + padding for y in surface], dots),
                [max(0, min(dots, math.floor(y - padding - 0.5) + 1)) for y in clipping],
            )
        self.wet_rows = [
            min(rows) // 4 for rows in zip(self.waterline[::2], self.waterline[1::2], strict=True)
        ]
        self.open_starts, self.open_ends = _open_water_rows(self.waterline, self.focus, height)

    def start_row(self, row: int) -> None:
        """Move to *row* and forget the previous row's shades."""
        self.lights = self.light.rows[row]
        # Shades by depth band and lighting level, built only when a row uses them.
        self.codes: list[list[_WaterShade | None]] = [
            [None] * len(self.shades) for _ in range(len(self.depth_edges) + 1)
        ]


def _shoreline_cell(
    layers: tuple[_WaterLayer, ...], tables: _DotTables, row: int, col: int
) -> tuple[int, _WaterLayer | None]:
    """Composite a character that a silhouette passes through or close to.

    *tables* must start at this row; see :func:`_dot_tables`. Returns the
    character's dots and the nearest layer that lit any of them.
    """
    left_from, right_from, left_dot, right_dot = tables
    mask = covered = 0
    owner = None
    left, right = col * 2, col * 2 + 1
    for layer in layers:
        surface_left, surface_right = layer.waterline[left], layer.waterline[right]
        fill = left_from[surface_left] | right_from[surface_right]
        exposed = fill & ~covered
        if not exposed:
            continue
        covered |= fill
        cutoff = layer.cutoff
        if cutoff is not None:
            exposed &= ~(left_from[cutoff[left]] | right_from[cutoff[right]])
        if exposed:
            ambient, highlights, _ = layer.lights[col] or layer.light.sample(row, col)
            if highlights and layer.focus is not None:
                tops, bottoms = layer.focus
                highlights &= left_from[tops[left]] | right_from[tops[right]]
                highlights &= ~(left_from[bottoms[left]] | right_from[bottoms[right]])
            # The surface itself is always lit, as a solid rim one dot thick.
            rim = left_dot[surface_left] | right_dot[surface_right]
            visible = exposed & (ambient | highlights | rim)
            mask |= visible
            if visible and owner is None:
                owner = layer
        # Stop only once water covers every dot. Stopping at the first
        # partial crest erased the exposed rear water above it, leaving
        # rectangular gaps along overlaps. Texture holes still occlude.
        if covered == 0xFF:
            break
    return mask, owner


def render_idle_wave(
    tick: float,
    width: int,
    height: int,
    intensity: float = 0.0,
    wave_phase: float | None = None,
    light_cache: dict[int, _WaterLight] | None = None,
) -> list[str]:
    """Render rolling water with a caustic tessellation and subtle CRT texture.

    Returns *height* ANSI-colored strings, each *width* visible characters
    wide.  Each surface is sampled at the braille cell's true 2×4 resolution.
    Each layer carries its own moving material. A narrow, contour-following
    clearance clips rear water before it reaches a nearer wave's characters,
    so separate silhouettes and colors never get combined into one glyph.

    Drawing shares a thread with the keyboard, so cost matters. Sky is blank,
    open water reuses one light sample along each quiet stretch, and only the
    characters along a silhouette are composited dot by dot. An animation can
    pass the same *light_cache* dict every time to share light between frames;
    it saves work without changing what is drawn.
    """
    if _NO_COLOR or height <= 0 or width <= 0:
        return [" " * width] * max(height, 0)

    intensity = max(0.0, min(1.0, intensity))
    far_surface, middle_surface, foreground_surface = _idle_wave_surfaces(
        tick, width * 2, height, intensity, wave_phase
    )
    phase = tick * _wave_phase_step(intensity) if wave_phase is None else wave_phase
    # Busy water moves twice as fast, so its light can take steps twice as long.
    light_step = _LIGHT_PHASE_STEP * (1 + round(intensity))
    lights = {} if light_cache is None else light_cache
    for index, (speed, start) in enumerate(((1.0, 0.0), (0.71, 17.0), (0.44, 31.0))):
        # Layers take turns, so no single frame has to look up all the light.
        turn = index / 3
        light_phase = (math.floor(phase / light_step + turn + 1e-9) - turn) * light_step
        key = (width, height, light_phase * speed + start)
        if index not in lights or lights[index].key != key:
            lights[index] = _WaterLight(*key, index)
    foreground_clearance = _wave_clearance_surface(foreground_surface)
    middle_clearance = _wave_clearance_surface(middle_surface)

    # Idle water is visible enough to carry the screen; generation lifts it
    # steadily to the theme's brightest shade without changing hue.
    color_t = max(0.0, min(1.0, 0.24 + 0.76 * intensity + 0.02 * math.sin(tick * 0.03)))
    low, middle, high = _styles.IDLE_WAVE_COLORS
    if color_t < 0.5:
        active_color = _blend_color(low, middle, color_t * 2.0)
    else:
        active_color = _blend_color(middle, high, (color_t - 0.5) * 2.0)

    foreground = _WaterLayer(0, foreground_surface, None, None, 1.0, lights[0], height)
    # Distant water lifts slightly as the ocean gains energy, but never past
    # the layer in front of it.
    midwater = _WaterLayer(
        1,
        middle_surface,
        foreground_surface,
        foreground_clearance,
        _MIDDLE_DEPTH + 0.04 * intensity,
        lights[1],
        height,
    )
    distance = _WaterLayer(
        2,
        far_surface,
        [min(ys) for ys in zip(middle_surface, foreground_surface, strict=True)],
        [min(ys) for ys in zip(middle_clearance, foreground_clearance, strict=True)],
        _FAR_DEPTH + 0.06 * intensity,
        lights[2],
        height,
    )
    layers = (foreground, midwater, distance)  # Front to back.
    # The sparse 256-color palette turns a depth fade into a hard horizontal
    # cutoff (e.g. red 135 to red 95). Hold one body shade across each layer;
    # its moving phosphor texture still supplies caustics and depth cues.
    palette_codes = (
        tuple(
            _color_code(_scale_color(active_color, layer.brightness * layer.shades[0]))
            for layer in layers
        )
        if not _styles.TRUECOLOR
        else ()
    )

    # Empty sky still has to be cleared, but needs no material or contour work.
    # Skipping its samples keeps large-terminal input responsive.
    sky_rows = [min(rows) for rows in zip(*(layer.wet_rows for layer in layers), strict=True)]
    first_row = max(0, min(height, min(sky_rows)))
    open_starts = foreground.open_starts
    middle_starts, middle_ends = midwater.open_starts, midwater.open_ends
    far_starts, far_ends = distance.open_starts, distance.open_ends
    dot_tables = _dot_tables(height)
    rows: list[str] = [" " * width] * first_row
    for row in range(first_row, height):
        screen_shade = 1.0 - _SCREEN_DEPTH_FALLOFF * ((row + 0.5) / height)
        for layer in layers:
            layer.start_row(row)
        tables = tuple(table[(height - row) * 4 :] for table in dot_tables)
        cell_center = row * 4 + 2
        parts: list[str] = []
        append = parts.append
        current_color: str | None = None
        current_rgb: tuple[int, int, int] | None = None
        previous: _WaterShade | None = None

        for col, sky_row in enumerate(sky_rows):
            if row < sky_row:
                append(" ")
                continue
            if row >= open_starts[col]:
                layer = foreground
            elif middle_starts[col] <= row < middle_ends[col]:
                layer = midwater
            elif far_starts[col] <= row < far_ends[col]:
                layer = distance
            else:
                layer = None

            if layer is None:
                mask, layer = _shoreline_cell(layers, tables, row, col)
                if layer is None:
                    append(" ")
                    continue
                light = layer.lights[col][2]
            else:
                ambient, highlights, light = layer.lights[col] or layer.light.sample(row, col)
                mask = ambient | highlights

            if palette_codes:
                color = palette_codes[layer.index]
                if color != current_color:
                    append(color)
                    current_color = color
                append(_BRAILLE_GLYPHS[mask])
                continue

            surface_y = layer.surface_ys[col]
            depth_band = bisect_right(
                layer.depth_edges, (cell_center - 0.5 - surface_y) / layer.water_depths[col]
            )

            lighting_band = 0
            cell_depth = cell_center - surface_y
            if light > 0.0:
                if layer.occluder_ys is not None:
                    clearance = layer.occluder_ys[col] - cell_center
                    light *= max(
                        0.0,
                        min(
                            1.0,
                            (cell_depth - _SURFACE_RIM_DOTS) / _BACKGROUND_EFFECT_PADDING,
                            clearance / _BACKGROUND_EFFECT_PADDING,
                        ),
                    )
                lighting_band = round(light * layer.lighting_steps)
            if cell_depth < _CREST_FADE_DOTS:
                blend = max(0.0, cell_depth / _CREST_FADE_DOTS)
                blend = blend * blend * (3.0 - 2.0 * blend)
                shade_levels = layer.shades
                crest_light = shade_levels[0] + _CREST_LIGHTING_GAIN
                level = crest_light + (shade_levels[lighting_band] - crest_light) * blend
                lighting_band = layer.shade_order[bisect_left(layer.shade_midpoints, level)]

            code = layer.codes[depth_band][lighting_band]
            if code is None:
                shade = (
                    (
                        _SURFACE_SHADE
                        + (layer.deep_shade - _SURFACE_SHADE) * depth_band / len(layer.depth_edges)
                    )
                    * screen_shade
                    * layer.brightness
                )
                code = _water_shade(active_color, shade * layer.shades[lighting_band])
                layer.codes[depth_band][lighting_band] = code
            # Keep color runs open across blank texture to avoid excess SGR.
            if code is not previous:
                previous = code
                color, rgb, tolerance = code
                if color != current_color and (
                    current_rgb is None
                    or max(abs(a - b) for a, b in zip(rgb, current_rgb, strict=True)) > tolerance
                ):
                    append(color)
                    current_color = color
                    current_rgb = rgb
            append(_BRAILLE_GLYPHS[mask])

        if current_color is not None:
            append(S.RST)
        rows.append("".join(parts))

    return rows
