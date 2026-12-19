"""Palette extraction from media images and stateless LED effect renderers.

This module is intentionally free of Home Assistant imports so it can be
unit-tested standalone.
"""

from __future__ import annotations

import colorsys
import io
import logging
import math

from PIL import Image, ImageDraw

_LOGGER = logging.getLogger(__name__)

RGB = tuple[int, int, int]
FALLBACK_PALETTE: list[RGB] = [(255, 255, 255)]


# ------------------------------------------------------------------ palette extraction
def extract_palette(
    image_bytes: bytes,
    palette_size: int = 5,
    saturation_boost: float = 1.3,
    brightness_boost: float = 1.0,
) -> list[RGB]:
    """Extract the most prominent, LED-friendly colors from an image.

    Blocking (CPU bound) - run in an executor from async code.
    Returns a list of RGB tuples ordered by prominence.
    """
    if not image_bytes:
        return list(FALLBACK_PALETTE)

    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = img.convert("RGB")
            img.thumbnail((128, 128), Image.Resampling.LANCZOS)
            # Over-quantize, then score & de-duplicate down to palette_size
            quantized = img.quantize(
                colors=max(8, palette_size * 3), method=Image.Quantize.MEDIANCUT
            )
            palette = quantized.getpalette() or []
            color_counts = quantized.getcolors() or []
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Failed to decode image for color extraction: %s", err)
        return list(FALLBACK_PALETTE)

    if not color_counts or not palette:
        return list(FALLBACK_PALETTE)

    candidates: list[tuple[float, RGB]] = []
    for count, index in color_counts:
        r, g, b = palette[index * 3 : index * 3 + 3]
        _, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        # Favour colorful, reasonably bright colors over large dark/grey areas
        # (e.g. black album-art backgrounds), while still respecting area.
        score = count * (0.2 + s) * (0.15 + v)
        if v < 0.08:
            score *= 0.05  # near-black is useless on LEDs
        candidates.append((score, (r, g, b)))

    candidates.sort(key=lambda item: item[0], reverse=True)

    selected: list[RGB] = []
    for _, color in candidates:
        if all(_distance(color, other) > 45 for other in selected):
            selected.append(color)
        if len(selected) >= palette_size:
            break

    if not selected:
        return list(FALLBACK_PALETTE)

    return [enhance_color(c, saturation_boost, brightness_boost) for c in selected]


def generate_palette_image(
    palette: list[RGB],
    swatch_width: int = 32,
    height: int = 32,
) -> bytes:
    """Generate a PNG image showing the detected palette colors left to right.

    Height: 32px
    Width: 32px * palette_size
    """
    if not palette:
        palette = list(FALLBACK_PALETTE)
    width = max(1, len(palette) * swatch_width)
    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    for idx, color in enumerate(palette):
        x1 = idx * swatch_width
        x2 = (idx + 1) * swatch_width
        draw.rectangle([x1, 0, x2, height], fill=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def enhance_color(
    color: RGB, saturation_boost: float = 1.3, brightness_boost: float = 1.0
) -> RGB:
    """Boost saturation / brightness of a color for richer LED output."""
    r, g, b = color
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    s = min(1.0, s * saturation_boost)
    # LEDs look washed out / invisible at low values: normalise toward full value
    v = min(1.0, max(0.35, v * brightness_boost))
    nr, ng, nb = colorsys.hsv_to_rgb(h, s, v)
    return (round(nr * 255), round(ng * 255), round(nb * 255))


def rgb_to_hex(color: RGB) -> str:
    """Convert an RGB tuple to a #rrggbb string."""
    return "#{:02x}{:02x}{:02x}".format(*color)


def _distance(a: RGB, b: RGB) -> float:
    """Weighted (redmean) RGB distance - cheap approximation of perceived difference."""
    rmean = (a[0] + b[0]) / 2
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return (
        (2 + rmean / 256) * dr * dr + 4 * dg * dg + (2 + (255 - rmean) / 256) * db * db
    ) ** 0.5


# ------------------------------------------------------------------ effect rendering
def lerp(a: RGB, b: RGB, t: float) -> RGB:
    """Linear interpolation between two colors."""
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


def blend_frames(a: list[RGB], b: list[RGB], t: float) -> list[RGB]:
    """Crossfade two frames (used for transitions between palettes)."""
    if len(a) != len(b):
        return b
    return [lerp(x, y, t) for x, y in zip(a, b)]


def _smooth(t: float) -> float:
    return t * t * (3 - 2 * t)


def _scale(c: RGB, f: float) -> RGB:
    return (int(c[0] * f), int(c[1] * f), int(c[2] * f))


def _palette_at(palette: list[RGB], pos: float, cyclic: bool) -> RGB:
    """Sample a palette at a fractional position."""
    n = len(palette)
    if n == 1:
        return palette[0]
    if cyclic:
        pos %= n
        i = int(pos)
        return lerp(palette[i], palette[(i + 1) % n], _smooth(pos - i))
    pos = max(0.0, min(n - 1, pos))
    i = min(int(pos), n - 2)
    return lerp(palette[i], palette[i + 1], pos - i)


def _hash(i: int, j: int) -> int:
    return ((i * 2654435761) ^ (j * 40503) ^ 0x9E3779B9) & 0xFFFFFFFF


def apply_interleaved_gaps(frame: list[RGB], gap_size: int, block_size: int = 1) -> list[RGB]:
    """Interleave black / OFF (0, 0, 0) LEDs every block_size pixels in frame."""
    if gap_size <= 0:
        return frame
    num_leds = len(frame)
    out: list[RGB] = []
    period = block_size + gap_size
    for i in range(num_leds):
        if (i % period) < block_size:
            out.append(frame[i])
        else:
            out.append((0, 0, 0))
    return out


def render(
    effect: str,
    palette: list[RGB],
    num_leds: int,
    t: float,
    speed: float = 1.0,
    gap_size: int = 0,
) -> list[RGB]:
    """Render a frame.

    effect:   effect name (see const.EFFECTS)
    palette:  extracted colors, most prominent first (up to 12 colors)
    num_leds: number of LEDs on the strip
    t:        seconds since start
    speed:    multiplier (1.0 = normal)
    gap_size: number of black / OFF LEDs to insert evenly between color regions
    """
    if num_leds <= 0:
        return []
    if not palette:
        palette = [(255, 255, 255)]
    n = len(palette)

    if effect == "solid":
        base_frame = [palette[0]] * num_leds
        return apply_interleaved_gaps(base_frame, gap_size)

    if effect == "gradient":
        if num_leds == 1:
            base_frame = [palette[0]]
        else:
            base_frame = [
                _palette_at(palette, i / (num_leds - 1) * (n - 1), cyclic=False)
                for i in range(num_leds)
            ]
        return apply_interleaved_gaps(base_frame, gap_size)

    if effect == "segments":
        if gap_size <= 0:
            return [palette[min(n - 1, i * n // num_leds)] for i in range(num_leds)]

        # Evenly space n color segments separated by gap_size OFF LEDs
        num_gaps = n - 1
        total_gap_leds = num_gaps * gap_size
        if total_gap_leds >= num_leds:
            base_frame = [palette[min(n - 1, i * n // num_leds)] for i in range(num_leds)]
            return apply_interleaved_gaps(base_frame, gap_size)

        active_leds = num_leds - total_gap_leds
        seg_width = active_leds / n
        frame: list[RGB] = []
        for i in range(n):
            color = palette[i]
            count = int(round((i + 1) * seg_width)) - int(round(i * seg_width))
            frame.extend([color] * count)
            if i < n - 1:
                frame.extend([(0, 0, 0)] * gap_size)
        if len(frame) < num_leds:
            frame.extend([(0, 0, 0)] * (num_leds - len(frame)))
        return frame[:num_leds]

    if effect == "gap_blocks":
        # Each palette color is shown as a lit LED block separated by gap_size OFF LEDs
        gap = max(1, gap_size)
        block_len = 1
        period = block_len + gap
        frame = []
        for i in range(num_leds):
            color_idx = (i // period) % n
            if (i % period) < block_len:
                frame.append(palette[color_idx])
            else:
                frame.append((0, 0, 0))
        return frame

    if effect == "ambient":
        # Whole strip slowly drifts through the palette with a gentle swell
        color = _palette_at(palette, t * speed * 0.15, cyclic=True)
        swell = 0.85 + 0.15 * math.sin(t * speed * 0.8)
        base_frame = [_scale(color, swell)] * num_leds
        return apply_interleaved_gaps(base_frame, gap_size)

    if effect == "breathe":
        # Breathe on one color, switch to the next palette color at the bottom
        period = 4.0 / max(speed, 0.05)
        cycle = int(t / period)
        phase = (t % period) / period
        level = 0.08 + 0.92 * (0.5 - 0.5 * math.cos(phase * 2 * math.pi))
        base_frame = [_scale(palette[cycle % n], level)] * num_leds
        return apply_interleaved_gaps(base_frame, gap_size)

    if effect == "chase":
        # Palette dots/blocks scrolling along the strip separated by gaps
        if gap_size > 0:
            period = 1 + gap_size
            offset = t * speed * 2.0
            frame = []
            for i in range(num_leds):
                pos = i - offset * period
                idx = int(pos // period) % n
                if int(pos) % period < 1:
                    frame.append(palette[idx])
                else:
                    frame.append((0, 0, 0))
            return frame

        span = max(1, num_leds / 2)  # palette repeats twice along the strip
        offset = t * speed * 1.5
        return [
            _palette_at(palette, (i / span) * n - offset, cyclic=True)
            for i in range(num_leds)
        ]

    if effect == "twinkle":
        # Each LED fades in/out independently with a palette color per cycle
        base = _scale(palette[0], 0.12)
        frame = []
        for i in range(num_leds):
            rate = 0.25 + (_hash(i, 7) % 1000) / 1000 * 0.5
            pos = t * speed * rate + (_hash(i, 3) % 1000) / 1000
            cycle = int(pos)
            phase = pos - cycle
            level = max(0.0, math.sin(phase * math.pi)) ** 2
            color = palette[_hash(i, cycle) % n]
            frame.append(lerp(base, color, level))
        return apply_interleaved_gaps(frame, gap_size)

    # Fallback to solid
    base_frame = [palette[0]] * num_leds
    return apply_interleaved_gaps(base_frame, gap_size)
