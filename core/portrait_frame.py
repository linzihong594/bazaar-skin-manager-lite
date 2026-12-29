#!/usr/bin/env python3
"""Precision arched-frame clipping and position/scale transforms for portraits & standing art."""

from __future__ import annotations

from collections import OrderedDict
import math
from pathlib import Path
import threading
import weakref

from PIL import Image, ImageChops, ImageDraw

# Calibrated against The Bazaar's in-match hero portrait frame and upper event icon frame
# on a 1024x1024 portrait_gameplay canvas.
REF_SIZE = 1024.0
INNER_LEFT = 62.0
INNER_RIGHT = 962.0
INNER_BOTTOM = 938.0
ARCH_SHOULDER_Y = 278.0
ARCH_PEAK_Y = 168.0
BOTTOM_CORNER_RADIUS = 18.0

_GHOST_ALPHA_LUT = tuple(int(a * 0.22) for a in range(256))

_MAX_MASK_CACHE = 32
_MAX_CHECKER_CACHE = 32
_MAX_FRAME_LAYERS_CACHE = 32
_MAX_BG_CACHE = 16

# MainMenu 16:9 reference layout constants for standing_overlay preview (3840x2160 space)
STANDING_REF_WIDTH = 3840.0
STANDING_REF_HEIGHT = 2160.0
STANDING_ANCHOR_NORM_X = 1901.0 / 3840.0
STANDING_ANCHOR_NORM_Y = (2160.0 - 350.0) / 2160.0
STANDING_PLAY_NORM_CX = 3400.0 / 3840.0
STANDING_PLAY_NORM_CY = (2160.0 - 225.0) / 2160.0
STANDING_PLAY_NORM_W = 800.0 / 3840.0
STANDING_PLAY_NORM_H = 270.0 / 2160.0

_CACHE_LOCK = threading.RLock()
_CHECKER_CACHE: OrderedDict[tuple[int, int], Image.Image] = OrderedDict()
_ARCH_MASK_CACHE: OrderedDict[tuple[int, int, int], Image.Image] = OrderedDict()
_OPEN_TOP_MASK_CACHE: OrderedDict[tuple[int, int, int], Image.Image] = OrderedDict()
_FRAME_OVERLAY_CACHE: OrderedDict[tuple[int, bool], Image.Image] = OrderedDict()
_FRAME_LAYERS_CACHE: OrderedDict[
    tuple[int, bool, bool], tuple[Image.Image, Image.Image, Image.Image | None]
] = OrderedDict()
_BG_CLIPPED_CACHE: OrderedDict[
    tuple[int, int, tuple[int, int]], tuple[weakref.ReferenceType, Image.Image]
] = OrderedDict()
_STANDING_BG_CACHE: OrderedDict[
    tuple[int, int, int, tuple[int, int]], tuple[weakref.ReferenceType, Image.Image]
] = OrderedDict()
_CACHE_STATS: dict[str, int] = {
    "checker_hits": 0,
    "checker_misses": 0,
    "mask_hits": 0,
    "mask_misses": 0,
    "frame_layers_hits": 0,
    "frame_layers_misses": 0,
    "bg_hits": 0,
    "bg_misses": 0,
}


def clear_portrait_frame_caches() -> None:
    """Clear all bounded portrait/frame layer caches and reset statistics."""
    with _CACHE_LOCK:
        _CHECKER_CACHE.clear()
        _ARCH_MASK_CACHE.clear()
        _OPEN_TOP_MASK_CACHE.clear()
        _FRAME_OVERLAY_CACHE.clear()
        _FRAME_LAYERS_CACHE.clear()
        _BG_CLIPPED_CACHE.clear()
        _STANDING_BG_CACHE.clear()
        for k in _CACHE_STATS:
            _CACHE_STATS[k] = 0


def get_portrait_frame_cache_stats() -> dict[str, int]:
    """Return a snapshot of cache hit/miss counters and current entry counts."""
    with _CACHE_LOCK:
        stats = dict(_CACHE_STATS)
        stats["checker_entries"] = len(_CHECKER_CACHE)
        stats["arch_mask_entries"] = len(_ARCH_MASK_CACHE)
        stats["open_top_mask_entries"] = len(_OPEN_TOP_MASK_CACHE)
        stats["frame_layers_entries"] = len(_FRAME_LAYERS_CACHE)
        stats["bg_entries"] = len(_BG_CLIPPED_CACHE)
        return stats


def _lru_put(cache: OrderedDict, key, value, maxsize: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


def _get_checkerboard(width: int, height: int) -> Image.Image:
    """Return a cached opaque dark checkerboard RGBA image (read-only; callers must copy before mutating)."""
    key = (int(width), int(height))
    with _CACHE_LOCK:
        cached = _CHECKER_CACHE.get(key)
        if cached is not None:
            _CHECKER_CACHE.move_to_end(key)
            _CACHE_STATS["checker_hits"] += 1
            return cached
        _CACHE_STATS["checker_misses"] += 1

    img = Image.new("RGBA", key, (19, 24, 34, 255))
    draw = ImageDraw.Draw(img, "RGBA")
    tile = 16
    for y in range(0, key[1], tile):
        for x in range(0, key[0], tile):
            if ((x // tile) + (y // tile)) % 2:
                draw.rectangle([x, y, x + tile, y + tile], fill=(24, 30, 42, 255))

    with _CACHE_LOCK:
        _lru_put(_CHECKER_CACHE, key, img, _MAX_CHECKER_CACHE)
    return img


def _get_frame_overlay(preview_size: int, *, pop_out_top: bool) -> Image.Image:
    """Return a cached transparent RGBA image containing only the gold arch outline."""
    key = (int(preview_size), bool(pop_out_top))
    with _CACHE_LOCK:
        cached = _FRAME_OVERLAY_CACHE.get(key)
        if cached is not None:
            _FRAME_OVERLAY_CACHE.move_to_end(key)
            return cached

    overlay = Image.new("RGBA", (key[0], key[0]), (0, 0, 0, 0))
    pts = _arch_outline_points(float(key[0]), float(key[0]))
    pts.append(pts[0])
    odraw = ImageDraw.Draw(overlay, "RGBA")
    if pop_out_top:
        odraw.line(pts, fill=(180, 108, 12, 235), width=7)
        odraw.line(pts, fill=(245, 168, 28, 245), width=3)
    else:
        odraw.line(pts, fill=(245, 158, 11, 230), width=3)

    with _CACHE_LOCK:
        _lru_put(_FRAME_OVERLAY_CACHE, key, overlay, _MAX_FRAME_LAYERS_CACHE)
    return overlay


def _get_clipped_background(
    background_image: Image.Image,
    preview_size: int,
    arch_mask: Image.Image,
) -> Image.Image:
    """Return a cached arch-clipped background resized to (preview_size, preview_size)."""
    key = (id(background_image), int(preview_size), background_image.size)
    with _CACHE_LOCK:
        entry = _BG_CLIPPED_CACHE.get(key)
        if entry is not None:
            ref, cached_img = entry
            if ref() is background_image:
                _BG_CLIPPED_CACHE.move_to_end(key)
                _CACHE_STATS["bg_hits"] += 1
                return cached_img
            _BG_CLIPPED_CACHE.pop(key, None)
        _CACHE_STATS["bg_misses"] += 1

    bg_rgba = background_image if background_image.mode == "RGBA" else background_image.convert("RGBA")
    bg_resized = bg_rgba.resize((preview_size, preview_size), Image.Resampling.LANCZOS)
    bg_resized.putalpha(ImageChops.multiply(bg_resized.getchannel("A"), arch_mask))

    try:
        ref = weakref.ref(background_image)
    except TypeError:
        return bg_resized
    with _CACHE_LOCK:
        _lru_put(_BG_CLIPPED_CACHE, key, (ref, bg_resized), _MAX_BG_CACHE)
    return bg_resized


def _arch_outline_points(width: float, height: float) -> list[tuple[float, float]]:
    sx = width / REF_SIZE
    sy = height / REF_SIZE

    left = INNER_LEFT * sx
    right = INNER_RIGHT * sx
    bottom = INNER_BOTTOM * sy
    shoulder = ARCH_SHOULDER_Y * sy
    peak = ARCH_PEAK_Y * sy
    r_bot = BOTTOM_CORNER_RADIUS * min(sx, sy)
    cx = (left + right) * 0.5
    half_w = (right - left) * 0.5

    pts: list[tuple[float, float]] = []

    arch_steps = 128
    for i in range(arch_steps + 1):
        u = left + (right - left) * (i / arch_steps)
        t = abs(u - cx) / half_w
        arch_ratio = 0.80 * (1.0 - t * t) + 0.20 * (1.0 - t)
        v = shoulder - (shoulder - peak) * arch_ratio
        pts.append((u, v))

    pts.append((right, bottom - r_bot))
    for i in range(1, 17):
        ang = (math.pi * 0.5) * (i / 16.0)
        pts.append(
            (
                right - r_bot + r_bot * math.cos(ang),
                bottom - r_bot + r_bot * math.sin(ang),
            )
        )

    pts.append((left + r_bot, bottom))
    for i in range(1, 17):
        ang = math.pi * 0.5 + (math.pi * 0.5) * (i / 16.0)
        pts.append(
            (
                left + r_bot + r_bot * math.cos(ang),
                bottom - r_bot + r_bot * math.sin(ang),
            )
        )

    pts.append((left, shoulder))
    return pts


def _get_cached_arched_portrait_mask(
    size: tuple[int, int],
    *,
    supersample: int = 4,
) -> Image.Image:
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid portrait image size: {size}")
    key = (width, height, int(supersample))
    with _CACHE_LOCK:
        cached = _ARCH_MASK_CACHE.get(key)
        if cached is not None:
            _ARCH_MASK_CACHE.move_to_end(key)
            _CACHE_STATS["mask_hits"] += 1
            return cached
        _CACHE_STATS["mask_misses"] += 1

    w = width * supersample
    h = height * supersample
    pts = _arch_outline_points(float(w), float(h))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).polygon(pts, fill=255)
    result = mask.resize((width, height), Image.Resampling.LANCZOS)
    with _CACHE_LOCK:
        _lru_put(_ARCH_MASK_CACHE, key, result, _MAX_MASK_CACHE)
    return result


def build_arched_portrait_mask(
    size: tuple[int, int],
    *,
    supersample: int = 4,
) -> Image.Image:
    """Return an antialiased L-mode mask matching The Bazaar's arched portrait inner frame."""
    return _get_cached_arched_portrait_mask(size, supersample=supersample).copy()


def _get_cached_open_top_portrait_mask(
    size: tuple[int, int],
    *,
    supersample: int = 4,
) -> Image.Image:
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid portrait image size: {size}")
    key = (width, height, int(supersample))
    with _CACHE_LOCK:
        cached = _OPEN_TOP_MASK_CACHE.get(key)
        if cached is not None:
            _OPEN_TOP_MASK_CACHE.move_to_end(key)
            _CACHE_STATS["mask_hits"] += 1
            return cached
        _CACHE_STATS["mask_misses"] += 1

    w = float(width * supersample)
    h = float(height * supersample)
    sx = w / REF_SIZE
    sy = h / REF_SIZE
    left = INNER_LEFT * sx
    right = INNER_RIGHT * sx
    bottom = INNER_BOTTOM * sy
    r_bot = BOTTOM_CORNER_RADIUS * min(sx, sy)

    pts: list[tuple[float, float]] = [
        (left, 0.0),
        (right, 0.0),
        (right, bottom - r_bot),
    ]
    for i in range(1, 17):
        ang = (math.pi * 0.5) * (i / 16.0)
        pts.append(
            (
                right - r_bot + r_bot * math.cos(ang),
                bottom - r_bot + r_bot * math.sin(ang),
            )
        )
    pts.append((left + r_bot, bottom))
    for i in range(1, 17):
        ang = math.pi * 0.5 + (math.pi * 0.5) * (i / 16.0)
        pts.append(
            (
                left + r_bot + r_bot * math.cos(ang),
                bottom - r_bot + r_bot * math.sin(ang),
            )
        )
    pts.append((left, 0.0))

    mask = Image.new("L", (int(w), int(h)), 0)
    ImageDraw.Draw(mask).polygon(pts, fill=255)
    result = mask.resize((width, height), Image.Resampling.LANCZOS)
    with _CACHE_LOCK:
        _lru_put(_OPEN_TOP_MASK_CACHE, key, result, _MAX_MASK_CACHE)
    return result


def build_open_top_portrait_mask(
    size: tuple[int, int],
    *,
    supersample: int = 4,
) -> Image.Image:
    """Return an antialiased L-mode mask clipped on left/bottom/right with the top arch left open (3D pop-out)."""
    return _get_cached_open_top_portrait_mask(size, supersample=supersample).copy()


def has_transparent_portrait_backdrop(source: Image.Image) -> bool:
    """Detect whether a portrait image is a transparent cutout suitable for 3D open-top pop-out."""
    rgba = source.convert("RGBA")
    w, h = rgba.size
    if w < 16 or h < 16:
        return False
    alpha = rgba.getchannel("A")
    # Sample top corners & top edge band: cutouts have transparent upper corners/sky
    band_h = max(4, int(h * 0.10))
    samples = [
        alpha.getpixel((2, 2)),
        alpha.getpixel((w - 3, 2)),
        alpha.getpixel((int(w * 0.12), 2)),
        alpha.getpixel((int(w * 0.88), 2)),
        alpha.getpixel((2, band_h)),
        alpha.getpixel((w - 3, band_h)),
        alpha.getpixel((int(w * 0.12), band_h)),
        alpha.getpixel((int(w * 0.88), band_h)),
    ]
    transparent_count = sum(1 for a in samples if a < 24)
    return transparent_count >= 6


def transform_image_on_canvas(
    source: Image.Image,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    anchor: tuple[float, float] = (0.5, 0.5),
    resampling: Image.Resampling = Image.Resampling.LANCZOS,
    uniform_offset: bool = False,
    expand_canvas: bool = False,
) -> Image.Image:
    """Non-destructively scale and translate an RGBA image within its canvas.

    ``offset_x`` (right positive) and ``offset_y`` (down positive) are normalized
    in 1024-px reference units so values remain consistent across image resolutions.
    When ``uniform_offset`` is True, both X and Y offsets use ``max(cw, ch) / 1024.0``
    so non-square standing art moves isotropically.
    When ``expand_canvas`` is True, overflowing scaled/shifted content expands the
    canvas symmetrically (preserving the anchor point, capped at ``max(cw, ch) * 2``)
    instead of hard-clipping heads or hands.
    """
    image = source if source.mode == "RGBA" else source.convert("RGBA")
    scale = max(0.1, min(4.0, float(scale)))
    if abs(scale - 1.0) < 1e-4 and abs(offset_x) < 1e-4 and abs(offset_y) < 1e-4:
        return image.copy() if image is source else image

    cw, ch = image.size
    new_w = max(1, round(cw * scale))
    new_h = max(1, round(ch * scale))
    scaled = image.resize((new_w, new_h), resampling)

    ax, ay = anchor
    if uniform_offset:
        offset_basis = max(cw, ch) / REF_SIZE
        offset_scale_x = offset_basis
        offset_scale_y = offset_basis
    else:
        offset_scale_x = cw / REF_SIZE
        offset_scale_y = ch / REF_SIZE

    px = round(cw * ax - new_w * ax + float(offset_x) * offset_scale_x)
    py = round(ch * ay - new_h * ay + float(offset_y) * offset_scale_y)

    if not expand_canvas:
        canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        canvas.paste(scaled, (px, py), scaled)
        return canvas

    max_dim = max(cw, ch) * 2
    over_left = max(0, -px)
    over_right = max(0, (px + new_w) - cw)
    over_top = max(0, -py)
    over_bottom = max(0, (py + new_h) - ch)

    if ax <= 0.01:
        pad_left = 0
        pad_right = min(over_right, max(0, max_dim - cw))
    elif ax >= 0.99:
        pad_right = 0
        pad_left = min(over_left, max(0, max_dim - cw))
    else:
        pad_x = min(max(over_left, over_right), max(0, (max_dim - cw) // 2))
        pad_left = pad_x
        pad_right = pad_x

    if ay >= 0.99:
        pad_bottom = 0
        pad_top = min(over_top, max(0, max_dim - ch))
    elif ay <= 0.01:
        pad_top = 0
        pad_bottom = min(over_bottom, max(0, max_dim - ch))
    else:
        pad_y = min(max(over_top, over_bottom), max(0, (max_dim - ch) // 2))
        pad_top = pad_y
        pad_bottom = pad_y

    out_w = cw + pad_left + pad_right
    out_h = ch + pad_top + pad_bottom
    canvas = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    canvas.paste(scaled, (px + pad_left, py + pad_top), scaled)
    return canvas


def _transform_to_target_canvas(
    source: Image.Image,
    target_size: tuple[int, int],
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    anchor: tuple[float, float] = (0.5, 0.5),
    resampling: Image.Resampling = Image.Resampling.LANCZOS,
) -> Image.Image:
    """Scale and translate ``source`` directly onto a ``target_size`` RGBA canvas in one pass."""
    image = source if source.mode == "RGBA" else source.convert("RGBA")
    tw, th = target_size
    scale = max(0.1, min(4.0, float(scale)))
    if abs(scale - 1.0) < 1e-4 and abs(offset_x) < 1e-4 and abs(offset_y) < 1e-4:
        if image.size == (tw, th):
            return image.copy()
        return image.resize((tw, th), resampling)

    new_w = max(1, round(tw * scale))
    new_h = max(1, round(th * scale))
    scaled = image.resize((new_w, new_h), resampling)

    ax, ay = anchor
    px = round(tw * ax - new_w * ax + float(offset_x) * (tw / REF_SIZE))
    py = round(th * ay - new_h * ay + float(offset_y) * (th / REF_SIZE))

    canvas = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    canvas.paste(scaled, (px, py), scaled)
    return canvas


def apply_arched_portrait_mask(
    source: Image.Image,
    *,
    pop_out_top: bool = False,
) -> Image.Image:
    """Clip an RGBA image to the in-match portrait frame (closed arch or open-top 3D pop-out)."""
    image = source.convert("RGBA")
    mask = (
        _get_cached_open_top_portrait_mask(image.size)
        if pop_out_top
        else _get_cached_arched_portrait_mask(image.size)
    )
    image.putalpha(ImageChops.multiply(image.getchannel("A"), mask))
    return image


def apply_portrait_transform_and_clip(
    source: Image.Image,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    pop_out_top: bool = False,
) -> Image.Image:
    """Apply user position/scale transform then clip cleanly to the portrait frame."""
    transformed = transform_image_on_canvas(
        source,
        offset_x=offset_x,
        offset_y=offset_y,
        scale=scale,
        anchor=(0.5, 0.5),
    )
    return apply_arched_portrait_mask(transformed, pop_out_top=pop_out_top)


def _get_cached_frame_layers(
    preview_size: int,
    *,
    pop_out_top: bool,
    show_frame: bool,
) -> tuple[Image.Image, Image.Image, Image.Image | None]:
    """Return cached base ``(underlay_rgba, clip_mask_L, overlay_frame_rgba_or_None)`` for no-bg mode."""
    key = (int(preview_size), bool(pop_out_top), bool(show_frame))
    with _CACHE_LOCK:
        cached = _FRAME_LAYERS_CACHE.get(key)
        if cached is not None:
            _FRAME_LAYERS_CACHE.move_to_end(key)
            _CACHE_STATS["frame_layers_hits"] += 1
            return cached
        _CACHE_STATS["frame_layers_misses"] += 1

    size = key[0]
    checker = _get_checkerboard(size, size)
    arch_mask = _get_cached_arched_portrait_mask((size, size), supersample=2)

    if pop_out_top:
        underlay = checker.copy()
        if show_frame:
            underlay.alpha_composite(_get_frame_overlay(size, pop_out_top=True))
        clip_mask = _get_cached_open_top_portrait_mask((size, size), supersample=2)
        result: tuple[Image.Image, Image.Image, Image.Image | None] = (underlay, clip_mask, None)
    else:
        overlay = _get_frame_overlay(size, pop_out_top=False) if show_frame else None
        result = (checker, arch_mask, overlay)

    with _CACHE_LOCK:
        _lru_put(_FRAME_LAYERS_CACHE, key, result, _MAX_FRAME_LAYERS_CACHE)
    return result


def build_portrait_frame_layers(
    preview_size: int = 360,
    *,
    pop_out_top: bool = True,
    background_image: Image.Image | None = None,
    show_frame: bool = True,
) -> tuple[Image.Image, Image.Image, Image.Image | None]:
    """Build reusable preview layers for live Spine and static portrait rendering.

    Returns ``(underlay_rgba, clip_mask_L, overlay_frame_rgba_or_None)`` where:
    - ``underlay_rgba`` is an opaque (preview_size, preview_size) dark checkerboard
      with optional arch-clipped ``background_image`` and (when ``pop_out_top`` and
      ``show_frame`` are True) the gold arch frame drawn behind the character.
    - ``clip_mask_L`` is the open-top or closed-arch clip mask matching in-game geometry.
    - ``overlay_frame`` is ``None`` for open-top mode (or ``show_frame=False``), or the
      gold arch frame on transparent RGBA to composite on top in closed-arch mode.
    """
    size = int(preview_size)
    if background_image is None:
        return _get_cached_frame_layers(
            size,
            pop_out_top=pop_out_top,
            show_frame=show_frame,
        )

    underlay = _get_checkerboard(size, size).copy()
    arch_mask = _get_cached_arched_portrait_mask((size, size), supersample=2)
    bg_clipped = _get_clipped_background(background_image, size, arch_mask)
    underlay.alpha_composite(bg_clipped)

    if pop_out_top:
        if show_frame:
            underlay.alpha_composite(_get_frame_overlay(size, pop_out_top=True))
        clip_mask = _get_cached_open_top_portrait_mask((size, size), supersample=2)
        return underlay, clip_mask, None

    overlay = _get_frame_overlay(size, pop_out_top=False) if show_frame else None
    return underlay, arch_mask, overlay


def render_portrait_preview_with_frame(
    source: Image.Image,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    preview_size: int = 360,
    pop_out_top: bool = False,
    background_image: Image.Image | None = None,
    fast_preview: bool = False,
) -> Image.Image:
    """Render an interactive dark-theme preview showing the clipped portrait + arch guide.

    When ``pop_out_top`` is True, draws the optional ``background_image`` inside the
    closed arch, then the gold arch frame, and finally the open-top character ON TOP
    of the arch to faithfully preview the in-game 3D pop-out layering.
    When ``fast_preview`` is True, uses ``BILINEAR`` resampling for responsive drag/slider updates.
    """
    size = int(preview_size)
    resampling = Image.Resampling.BILINEAR if fast_preview else Image.Resampling.LANCZOS

    # Base checkerboard + optional arch-clipped background (both cached)
    arch_mask = _get_cached_arched_portrait_mask((size, size), supersample=2)
    canvas = _get_checkerboard(size, size).copy()
    if background_image is not None:
        canvas.alpha_composite(_get_clipped_background(background_image, size, arch_mask))

    # Transform foreground portrait directly onto preview_size canvas (single resampling pass)
    transformed = _transform_to_target_canvas(
        source,
        (size, size),
        offset_x=offset_x,
        offset_y=offset_y,
        scale=scale,
        anchor=(0.5, 0.5),
        resampling=resampling,
    )
    src_alpha = transformed.getchannel("A")
    ghost = transformed.copy()
    ghost.putalpha(src_alpha.point(_GHOST_ALPHA_LUT))
    canvas.alpha_composite(ghost)

    if pop_out_top:
        # Layer 2 (behind character): cached gold-orange arch frame
        canvas.alpha_composite(_get_frame_overlay(size, pop_out_top=True))

        # Layer 3 (in front of arch): open-top 3D pop-out character using cached mask
        fg_mask = _get_cached_open_top_portrait_mask((size, size), supersample=2)
        transformed.putalpha(ImageChops.multiply(src_alpha, fg_mask))
        canvas.alpha_composite(transformed)
    else:
        # Standard closed-arch clip with cached frame overlay drawn on top
        transformed.putalpha(ImageChops.multiply(src_alpha, arch_mask))
        canvas.alpha_composite(transformed)
        canvas.alpha_composite(_get_frame_overlay(size, pop_out_top=False))
    return canvas


def _get_resized_standing_background(
    background_image: Image.Image,
    width: int,
    height: int,
) -> Image.Image:
    """Return a cached RGBA standing preview background resized to (width, height)."""
    key = (id(background_image), int(width), int(height), background_image.size)
    with _CACHE_LOCK:
        entry = _STANDING_BG_CACHE.get(key)
        if entry is not None:
            ref, cached_img = entry
            if ref() is background_image:
                _STANDING_BG_CACHE.move_to_end(key)
                _CACHE_STATS["bg_hits"] += 1
                return cached_img
            _STANDING_BG_CACHE.pop(key, None)
        _CACHE_STATS["bg_misses"] += 1

    bg_rgba = background_image if background_image.mode == "RGBA" else background_image.convert("RGBA")
    bg_resized = bg_rgba.resize((int(width), int(height)), Image.Resampling.LANCZOS)
    try:
        ref = weakref.ref(background_image)
    except TypeError:
        return bg_resized
    with _CACHE_LOCK:
        _lru_put(_STANDING_BG_CACHE, key, (ref, bg_resized), _MAX_BG_CACHE)
    return bg_resized


def _alpha_composite_clipped(
    dest: Image.Image,
    src: Image.Image,
    pos: tuple[int, int],
) -> None:
    """Alpha-composite ``src`` onto ``dest`` at arbitrary (possibly negative/overflowing) ``pos``."""
    x, y = int(pos[0]), int(pos[1])
    dw, dh = dest.size
    sw, sh = src.size
    src_x0 = max(0, -x)
    src_y0 = max(0, -y)
    dst_x0 = max(0, x)
    dst_y0 = max(0, y)
    copy_w = min(sw - src_x0, dw - dst_x0)
    copy_h = min(sh - src_y0, dh - dst_y0)
    if copy_w <= 0 or copy_h <= 0:
        return
    if src_x0 == 0 and src_y0 == 0 and copy_w == sw and copy_h == sh:
        dest.alpha_composite(src, (dst_x0, dst_y0))
    else:
        region = src.crop((src_x0, src_y0, src_x0 + copy_w, src_y0 + copy_h))
        dest.alpha_composite(region, (dst_x0, dst_y0))


def compute_standing_preview_layout(
    source_size: tuple[int, int],
    preview_size: tuple[int, int],
    *,
    aspect_ratio: float = 16.0 / 9.0,
) -> dict[str, float | int]:
    """Compute exact 16:9 MainMenu-aligned standing preview geometry and drag scale."""
    sw = max(1, int(source_size[0]))
    sh = max(1, int(source_size[1]))
    pw = max(1, int(preview_size[0]))
    ph = max(1, int(preview_size[1]))
    ar = max(0.5, float(aspect_ratio))

    vw = max(1, min(pw, round(ph * ar)))
    vh = max(1, min(ph, round(pw / ar)))
    vx = (pw - vw) // 2
    vy = (ph - vh) // 2

    # Default scale=1.0 standing art fills ~78% of viewport height (capped at 68% width)
    base_scale = min((vh * 0.78) / sh, (vw * 0.68) / sw)
    px_per_offset_unit = base_scale * (max(sw, sh) / REF_SIZE)

    anchor_x = vx + vw * STANDING_ANCHOR_NORM_X
    anchor_y = vy + vh * STANDING_ANCHOR_NORM_Y
    return {
        "vx": vx,
        "vy": vy,
        "vw": vw,
        "vh": vh,
        "anchor_x": anchor_x,
        "anchor_y": anchor_y,
        "base_scale": base_scale,
        "base_w": sw * base_scale,
        "base_h": sh * base_scale,
        "px_per_offset_unit": px_per_offset_unit,
    }


def render_standing_preview(
    source: Image.Image,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    preview_size: tuple[int, int] = (320, 400),
    fast_preview: bool = False,
    background_image: Image.Image | None = None,
    show_guides: bool = True,
    metrics_out: dict | None = None,
) -> Image.Image:
    """Render a dark-theme 16:9 MainMenu-aligned preview of standing_overlay anchored to bottom center.

    Populates ``canvas.info["px_per_offset_unit"]`` (and optional ``metrics_out``) with the
    exact screen-pixels-per-offset-unit ratio so UI drag tracks the pointer 1:1.
    """
    pw, ph = max(1, int(preview_size[0])), max(1, int(preview_size[1]))
    image = source if source.mode == "RGBA" else source.convert("RGBA")
    sw, sh = image.size
    scale = max(0.1, min(4.0, float(scale)))
    resampling = Image.Resampling.BILINEAR if fast_preview else Image.Resampling.LANCZOS

    layout = compute_standing_preview_layout((sw, sh), (pw, ph))
    vx = int(layout["vx"])
    vy = int(layout["vy"])
    vw = int(layout["vw"])
    vh = int(layout["vh"])
    base_scale = float(layout["base_scale"])
    px_per_offset_unit = float(layout["px_per_offset_unit"])

    canvas = Image.new("RGBA", (pw, ph), (17, 21, 28, 255))
    if background_image is not None:
        vp = _get_resized_standing_background(background_image, vw, vh).copy()
    else:
        vp = _get_checkerboard(vw, vh).copy()

    disp_w = max(1, round(sw * base_scale * scale))
    disp_h = max(1, round(sh * base_scale * scale))
    scaled = image.resize((disp_w, disp_h), resampling)

    local_anchor_x = vw * STANDING_ANCHOR_NORM_X
    local_anchor_y = vh * STANDING_ANCHOR_NORM_Y
    local_x = round(local_anchor_x - disp_w * 0.5 + float(offset_x) * px_per_offset_unit)
    local_y = round(local_anchor_y - disp_h + float(offset_y) * px_per_offset_unit)
    _alpha_composite_clipped(vp, scaled, (local_x, local_y))

    if show_guides:
        draw = ImageDraw.Draw(vp, "RGBA")
        # 16:9 viewport frame border
        draw.rectangle([0, 0, vw - 1, vh - 1], outline=(59, 130, 246, 140), width=1)
        # Default standing envelope & bottom-center feet anchor reference
        base_w = float(layout["base_w"])
        base_h = float(layout["base_h"])
        bx0 = round(local_anchor_x - base_w * 0.5)
        by0 = round(local_anchor_y - base_h)
        bx1 = round(local_anchor_x + base_w * 0.5)
        by1 = round(local_anchor_y)
        draw.rectangle([bx0, by0, bx1, by1], outline=(96, 165, 250, 95), width=1)
        # Feet baseline & crosshair
        ax_i = round(local_anchor_x)
        ay_i = round(local_anchor_y)
        draw.line([(bx0, ay_i), (bx1, ay_i)], fill=(250, 204, 21, 165), width=2)
        draw.line([(ax_i - 8, ay_i), (ax_i + 8, ay_i)], fill=(250, 204, 21, 225), width=2)
        draw.line([(ax_i, ay_i - 8), (ax_i, ay_i + 8)], fill=(250, 204, 21, 225), width=2)
        # MainMenu Play button reference area
        pcx = vw * STANDING_PLAY_NORM_CX
        pcy = vh * STANDING_PLAY_NORM_CY
        prw = vw * STANDING_PLAY_NORM_W
        prh = vh * STANDING_PLAY_NORM_H
        draw.rounded_rectangle(
            (pcx - prw / 2, pcy - prh / 2, pcx + prw / 2, pcy + prh / 2),
            radius=max(4, round(prh * 0.35)),
            fill=(14, 102, 166, 155),
            outline=(255, 207, 91, 210),
            width=max(1, round(vw / 960.0)),
        )

    canvas.alpha_composite(vp, (vx, vy))
    canvas.info["px_per_offset_unit"] = px_per_offset_unit
    canvas.info["standing_layout"] = layout
    if metrics_out is not None:
        metrics_out.update(layout)
    return canvas


def clip_portrait_file_in_place(
    path: Path,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    pop_out_top: bool | None = None,
) -> bool:
    """Apply optional position/scale transform and arched/open-top clipping to a PNG file in place."""
    if not path.is_file():
        return False
    with Image.open(path) as loaded:
        use_pop_out = (
            has_transparent_portrait_backdrop(loaded)
            if pop_out_top is None
            else bool(pop_out_top)
        )
        clipped = apply_portrait_transform_and_clip(
            loaded,
            offset_x=offset_x,
            offset_y=offset_y,
            scale=scale,
            pop_out_top=use_pop_out,
        )
    clipped.save(path, format="PNG")
    return True


def clip_portrait_sheet_in_place(
    path: Path,
    *,
    cols: int,
    rows: int,
    frames: int,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    pop_out_top: bool | None = True,
) -> bool:
    """Apply optional user transform & clip to every cell of an animated portrait sprite sheet."""
    if not path.is_file() or cols <= 0 or rows <= 0 or frames <= 0:
        return False
    use_pop_out = True if pop_out_top is None else bool(pop_out_top)
    # Fast path: pre-clipped open-top sheet with identity transform needs no reprocessing
    if (
        use_pop_out
        and abs(offset_x) < 1e-4
        and abs(offset_y) < 1e-4
        and abs(scale - 1.0) < 1e-4
    ):
        return False
    with Image.open(path) as loaded:
        sheet = loaded.convert("RGBA")
        sw, sh = sheet.size
        cell_w = sw // cols
        cell_h = sh // rows
        if cell_w < 16 or cell_h < 16:
            return False
        mask = (
            build_open_top_portrait_mask((cell_w, cell_h), supersample=2)
            if use_pop_out
            else build_arched_portrait_mask((cell_w, cell_h), supersample=2)
        )
        out = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        total = min(frames, cols * rows)
        for i in range(total):
            c = i % cols
            r = i // cols
            box = (c * cell_w, r * cell_h, (c + 1) * cell_w, (r + 1) * cell_h)
            cell = sheet.crop(box)
            transformed = transform_image_on_canvas(
                cell,
                offset_x=offset_x,
                offset_y=offset_y,
                scale=scale,
                anchor=(0.5, 0.5),
            )
            transformed.putalpha(ImageChops.multiply(transformed.getchannel("A"), mask))
            out.paste(transformed, (c * cell_w, r * cell_h))
    out.save(path, format="PNG")
    return True


def transform_standing_file_in_place(
    path: Path,
    *,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale: float = 1.0,
    uniform_offset: bool = True,
    expand_canvas: bool = True,
) -> bool:
    """Apply position/scale transform (bottom-center anchored) to standing_overlay in place."""
    if not path.is_file():
        return False
    if abs(scale - 1.0) < 1e-4 and abs(offset_x) < 1e-4 and abs(offset_y) < 1e-4:
        return False
    with Image.open(path) as loaded:
        transformed = transform_image_on_canvas(
            loaded,
            offset_x=offset_x,
            offset_y=offset_y,
            scale=scale,
            anchor=(0.5, 1.0),
            uniform_offset=uniform_offset,
            expand_canvas=expand_canvas,
        )
    transformed.save(path, format="PNG")
    return True
