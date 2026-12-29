#!/usr/bin/env python3
"""Pure-Python scene projection and UI guide model calibrated from live WorkshopLayouts.json.

Coordinate conventions (shared contract with ui/settings_dialog.py):
- Reference canvas height is fixed at ``REFERENCE_HEIGHT = 2160.0`` and width scales
  with viewport aspect ratio: ``ref_w = REFERENCE_HEIGHT * aspect_ratio_value(aspect)``
  (3840.0 for 16:9, 3456.0 for 16:10, 5040.0 for 21:9).
- ``anchor_x`` (left-to-right) and ``anchor_y_bottom`` (bottom-to-top) are expressed
  in ``(ref_w, ref_h)`` reference pixels, matching ``px_per_ui_unit``.
- ``guides`` entries are ``{"label", "x", "y", "w", "h", "kind"}`` where ``(x, y)`` is
  the **center** normalized to ``[0, 1]`` in **top-down** viewport coordinates
  (0 = left/top, 1 = right/bottom) and ``(w, h)`` is the normalized span.
  - ``"box"`` / ``"circle"`` bounding box: ``(x - w/2, y - h/2, x + w/2, y + h/2)``
  - ``"line"`` endpoints: ``(x - w/2, y - h/2) -> (x + w/2, y + h/2)``
"""

from __future__ import annotations

import math
from typing import Any

REFERENCE_WIDTH: float = 3840.0
REFERENCE_HEIGHT: float = 2160.0
SUPPORTED_ASPECTS: tuple[str, ...] = ("16:9", "16:10", "21:9")
SUPPORTED_UI_SCALES: tuple[float, ...] = (1.0, 0.9, 0.85, 0.75)

SCENE_KEYS: tuple[str, ...] = (
    "MainMenu",
    "PvpScreen",
    "EndOfDayScreen",
    "EndOfGameScreen",
    "CollectionsScreen",
)

# 100 UI offset units = 1.0 Unity world unit (matches ScenePlacementAndVfx.cs WorldUnitsPerUiUnit = 0.01f)
UI_UNITS_PER_WORLD_UNIT: float = 100.0
AUTO_NORMALIZE_MIN_MULT: float = 0.20
AUTO_NORMALIZE_MAX_MULT: float = 2.50

# Canonical 16:9 UI=1.0 calibrated anchors (ref_w=3840, ref_h=2160, bottom-left origin)
_CANONICAL_ANCHORS_16_9: dict[str, tuple[float, float]] = {
    "MainMenu": (1901.0, 350.0),
    "PvpScreen": (916.0, 160.0),
    "EndOfDayScreen": (1245.0, 95.0),
    "EndOfGameScreen": (512.0, 104.0),
    "CollectionsScreen": (1462.0, 238.0),
}

# Canonical un-normalized native scene scale ratios relative to MainMenu (used when
# bundle_metrics is unavailable so toggling auto_normalize produces realistic visual feedback).
_CANONICAL_SCENE_SCALE_RATIOS: dict[str, float] = {
    "MainMenu": 1.00,
    "PvpScreen": 1.45,
    "EndOfDayScreen": 1.35,
    "EndOfGameScreen": 1.50,
    "CollectionsScreen": 1.25,
}

# ---- Exact Unity parameters extracted from WorkshopLayouts.json ----
# MainMenu (MainCanvas)
_MM_BASE_PX_PER_UI_UNIT: float = 2.16
_MM_READY_RIGHT_MARGIN: float = REFERENCE_WIDTH - 3400.0  # 440.0
_MM_READY_BOTTOM_CENTER: float = 225.0
_MM_READY_W: float = 800.0
_MM_READY_H: float = 270.0

# PvpScreen (VersusScreen_P)
_PVP_DESIGN_W: float = 3840.0
_PVP_DESIGN_H: float = 2160.0
_PVP_MATCH_W_OR_H: float = 0.8100000023841858
_PVP_COL_SPACING: float = 400.0
_PVP_PLACEHOLDER_SCALE: float = 0.6000000238418579
_PVP_MOUNT_LOCAL_X: float = 1778.0
_PVP_MOUNT_LOCAL_Y: float = 1817.0
_PVP_MOUNT_SCALE: float = 335.0
_PVP_LEFT_DATA_X: float = 95.0
_PVP_LEFT_DATA_Y: float = 470.0
_PVP_DATA_W: float = 1059.739990234375
_PVP_DATA_H: float = 196.0

# EndOfDayScreen (CMVC_Desktop 3D perspective camera, unaffected by ui_scale)
_EOD_CAM_Y: float = 47.5
_EOD_CAM_Z: float = 0.10999999940395355
_EOD_CAM_FOV_DEG: float = 19.0
_EOD_PLAYABLE_Y: float = 38.65999984741211
_EOD_ROOT_Z: float = 0.10999999940395355
_EOD_CHAR_X: float = 0.5299999713897705
_EOD_CHAR_Z: float = -1.0199999809265137
_EOD_CHAR_SCALE: float = 0.2759380638599396
_EOD_ANIM_CTRL_X: float = -1.909999966621399
_EOD_ANIM_CTRL_Y: float = 3.6700003147125244
_EOD_DAY_TEXT_X: float = 1.059999942779541
_EOD_DAY_TEXT_Y: float = 0.20000000298023224
_EOD_DAY_TEXT_SIZE: float = 1.0

# EndOfGameScreen (Screen_EOG_3x1_CustomRules_Character_Camera + ScoreContainer + PlayerBanner + Continue)
_EOG_CHAR_DESIGN_W: float = 2113.10009765625
_EOG_CHAR_DESIGN_H: float = 1193.0999755859375
_EOG_PLAT_X: float = -720.6599731445312
_EOG_PLAT_Y: float = -605.0
_EOG_PLAT_W: float = 1191.0
_EOG_PLAT_SCALE: float = 0.8067607879638672
_EOG_MOUNT_X: float = 778.0
_EOG_MOUNT_Y: float = 745.0
_EOG_MOUNT_SCALE: float = 139.15220642089844
_EOG_SCORE_DESIGN_W: float = 3869.0
_EOG_SCORE_DESIGN_H: float = 2160.0

# CollectionsScreen (CollectionsDetails)
_COL_DESIGN_W: float = 3840.0
_COL_DESIGN_H: float = 2160.0
_COL_MOUNT_SCALE: float = 200.0


def aspect_ratio_value(aspect: str) -> float:
    """Parse an aspect ratio label (e.g. '16:9', '16:10', '21:9') into width/height."""
    raw = str(aspect or "16:9").strip()
    if ":" in raw:
        parts = raw.split(":", 1)
        try:
            w = float(parts[0].strip())
            h = float(parts[1].strip())
            if w > 0.0 and h > 0.0:
                return w / h
        except ValueError:
            pass
    try:
        val = float(raw)
        if val > 0.1:
            return val
    except ValueError:
        pass
    return 16.0 / 9.0


def _canvas_scaler_scale(
    ref_w: float,
    ref_h: float,
    *,
    design_w: float,
    design_h: float,
    match_width_or_height: float = 1.0,
    screen_match_mode: int = 0,
    scale_factor: float = 1.0,
    game_scale: bool = True,
    ui_scale: float = 1.0,
) -> float:
    """Unity CanvasScaler.ScaleWithScreenSize + UserInterfaceScale multiplier."""
    w_ratio = ref_w / design_w
    h_ratio = ref_h / design_h
    if screen_match_mode == 1:  # Expand
        scale = min(w_ratio, h_ratio)
    elif screen_match_mode == 2:  # Shrink
        scale = max(w_ratio, h_ratio)
    else:  # MatchWidthOrHeight
        scale = (w_ratio ** (1.0 - match_width_or_height)) * (
            h_ratio ** match_width_or_height
        )
    scale *= scale_factor
    if game_scale:
        scale *= ui_scale
    return max(1e-4, scale)


def _normalize_scene_key(scene_key: str) -> str:
    key = str(scene_key or "").strip()
    if key in ("", "__base__"):
        return "MainMenu"
    for known in SCENE_KEYS:
        if key.casefold() == known.casefold():
            return known
    return "MainMenu"


def _canvas_rect_to_guide(
    label: str,
    cx_canvas: float,
    cy_canvas: float,
    w_canvas: float,
    h_canvas: float,
    scale: float,
    ref_w: float,
    ref_h: float,
    *,
    kind: str = "box",
) -> dict[str, Any]:
    """Project a Unity Canvas-space rect (origin at screen center, Y up) to top-down [0, 1] guide."""
    x_norm = (cx_canvas * scale) / ref_w + 0.5
    y_bottom_norm = (cy_canvas * scale) / ref_h + 0.5
    y_top_norm = 1.0 - y_bottom_norm
    w_norm = abs(w_canvas * scale) / ref_w
    h_norm = abs(h_canvas * scale) / ref_h
    return {
        "label": label,
        "x": round(x_norm, 6),
        "y": round(y_top_norm, 6),
        "w": round(w_norm, 6),
        "h": round(h_norm, 6),
        "kind": kind,
    }


def _scene_mount_and_scale(
    scene_key: str,
    ref_w: float,
    ref_h: float,
    ui_scale: float,
) -> tuple[float, float, float, list[dict[str, Any]]]:
    """Compute (mount_x, mount_y_bottom, px_per_ui_unit, guides) for a scene at (ref_w, ref_h, ui_scale)."""
    if scene_key == "PvpScreen":
        s = _canvas_scaler_scale(
            ref_w,
            ref_h,
            design_w=_PVP_DESIGN_W,
            design_h=_PVP_DESIGN_H,
            match_width_or_height=_PVP_MATCH_W_OR_H,
            game_scale=True,
            ui_scale=ui_scale,
        )
        cw = ref_w / s
        ch = ref_h / s
        col_w = max(1.0, (cw - _PVP_COL_SPACING) * 0.5)
        left_cx = -(cw + _PVP_COL_SPACING) * 0.25
        right_cx = (cw + _PVP_COL_SPACING) * 0.25

        mount_cx = left_cx + _PVP_MOUNT_LOCAL_X * _PVP_PLACEHOLDER_SCALE
        mount_cy = (-ch * 0.5 - 0.5) + _PVP_MOUNT_LOCAL_Y * _PVP_PLACEHOLDER_SCALE
        mount_x = mount_cx * s + ref_w * 0.5
        mount_y_bottom = mount_cy * s + ref_h * 0.5
        px_per_ui = (
            (1.0 / UI_UNITS_PER_WORLD_UNIT)
            * _PVP_MOUNT_SCALE
            * _PVP_PLACEHOLDER_SCALE
            * s
        )

        guides = [
            {
                "label": "",
                "x": 0.5,
                "y": 0.5,
                "w": 0.0,
                "h": 1.0,
                "kind": "line",
            },
            _canvas_rect_to_guide(
                "对手区域",
                right_cx,
                0.0,
                col_w,
                ch * 0.96,
                s,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "己方信息区",
                left_cx + _PVP_LEFT_DATA_X,
                -ch * 0.5 + _PVP_LEFT_DATA_Y,
                _PVP_DATA_W,
                _PVP_DATA_H,
                s,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "对手信息区",
                right_cx - _PVP_LEFT_DATA_X,
                -ch * 0.5 + _PVP_LEFT_DATA_Y,
                _PVP_DATA_W,
                _PVP_DATA_H,
                s,
                ref_w,
                ref_h,
            ),
        ]
        return mount_x, mount_y_bottom, px_per_ui, guides

    if scene_key == "EndOfDayScreen":
        # 3D perspective camera (CMVC_Desktop): strictly unaffected by ui_scale.
        depth = _EOD_CAM_Y - _EOD_PLAYABLE_Y  # 8.84
        view_h_unit = 2.0 * math.tan(math.radians(_EOD_CAM_FOV_DEG * 0.5))
        vis_h = depth * view_h_unit
        viewport_aspect = ref_w / ref_h
        vis_w = vis_h * viewport_aspect

        # Character_SE rotated +90 deg X maps local (x, y, 0) -> world (x, 0, y)
        m_wx = _EOD_CHAR_X + _EOD_ANIM_CTRL_X * _EOD_CHAR_SCALE
        m_wz = _EOD_ROOT_Z + _EOD_CHAR_Z + _EOD_ANIM_CTRL_Y * _EOD_CHAR_SCALE
        mount_x = (m_wx / vis_w + 0.5) * ref_w
        mount_y_bottom = ((m_wz - _EOD_CAM_Z) / vis_h + 0.5) * ref_h
        px_per_world = (_EOD_CHAR_SCALE / vis_h) * ref_h
        px_per_ui = px_per_world / UI_UNITS_PER_WORLD_UNIT

        # Day_Text circle in 3D perspective space: at 16:9 lands at (0.702, 0.568)
        day_x = 0.5 + _EOD_DAY_TEXT_X / vis_w
        day_y = 0.5 + _EOD_DAY_TEXT_Y / vis_h
        day_w = _EOD_DAY_TEXT_SIZE / vis_w
        day_h = _EOD_DAY_TEXT_SIZE / vis_h
        guides = [
            {
                "label": "天数",
                "x": round(day_x, 6),
                "y": round(day_y, 6),
                "w": round(day_w, 6),
                "h": round(day_h, 6),
                "kind": "circle",
            }
        ]
        return mount_x, mount_y_bottom, px_per_ui, guides

    if scene_key == "EndOfGameScreen":
        s_char = _canvas_scaler_scale(
            ref_w,
            ref_h,
            design_w=_EOG_CHAR_DESIGN_W,
            design_h=_EOG_CHAR_DESIGN_H,
            match_width_or_height=1.0,
            game_scale=True,
            ui_scale=ui_scale,
        )
        cw = ref_w / s_char
        left_right_edge = -cw / 6.0
        plat_x = left_right_edge + _EOG_PLAT_X
        plat_y = _EOG_PLAT_Y
        # SkinEditParent anchor (0.5, 0.5) inside Platform_C_Camera (pivot=(0,0), width=1191)
        mount_cx = plat_x + (_EOG_PLAT_W * 0.5 + _EOG_MOUNT_X) * _EOG_PLAT_SCALE
        mount_cy = plat_y + _EOG_MOUNT_Y * _EOG_PLAT_SCALE
        mount_x = mount_cx * s_char + ref_w * 0.5
        mount_y_bottom = mount_cy * s_char + ref_h * 0.5
        px_per_ui = (
            (1.0 / UI_UNITS_PER_WORLD_UNIT)
            * _EOG_MOUNT_SCALE
            * _EOG_PLAT_SCALE
            * s_char
        )

        # ScoreContainer_FS_Canvas (Expand, gameScale=False)
        s_score = _canvas_scaler_scale(
            ref_w,
            ref_h,
            design_w=_EOG_SCORE_DESIGN_W,
            design_h=_EOG_SCORE_DESIGN_H,
            screen_match_mode=1,
            game_scale=False,
            ui_scale=ui_scale,
        )
        scw = ref_w / s_score
        score_root_cx = scw * 0.5 - 95.0 - 2660.0 * 0.5
        score_root_top = 591.0900268554688
        score_root_cy = score_root_top - 1313.0 * 0.5

        # PlayerBanner_FS_Canvas (Expand, gameScale=True)
        s_ui = _canvas_scaler_scale(
            ref_w,
            ref_h,
            design_w=REFERENCE_WIDTH,
            design_h=REFERENCE_HEIGHT,
            screen_match_mode=1,
            game_scale=True,
            ui_scale=ui_scale,
        )
        ucw = ref_w / s_ui
        uch = ref_h / s_ui

        guides = [
            _canvas_rect_to_guide(
                "卡牌栏",
                score_root_cx,
                score_root_cy + 260.0,
                2520.0 * 0.97,
                550.0 * 0.97,
                s_score,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "结算统计",
                score_root_cx,
                score_root_top - 1313.0 + 130.9,
                2660.0 - 210.0,
                266.0,
                s_score,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "玩家横幅",
                -ucw * 0.5 + 30.0 + 460.0,
                uch * 0.5 - 30.0 - 150.0,
                920.0,
                300.0,
                s_ui,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "继续",
                ucw * 0.5 - 126.0 - 185.0 - 400.0,
                -uch * 0.5 + 98.0 + 176.0 - 88.0,
                800.0,
                176.0,
                s_ui,
                ref_w,
                ref_h,
            ),
        ]
        return mount_x, mount_y_bottom, px_per_ui, guides

    if scene_key == "CollectionsScreen":
        s = _canvas_scaler_scale(
            ref_w,
            ref_h,
            design_w=_COL_DESIGN_W,
            design_h=_COL_DESIGN_H,
            match_width_or_height=1.0,
            game_scale=True,
            ui_scale=ui_scale,
        )
        cw = ref_w / s
        ch = ref_h / s
        mount_x = ref_w * 0.5
        mount_y_bottom = ref_h * 0.5
        px_per_ui = (1.0 / UI_UNITS_PER_WORLD_UNIT) * _COL_MOUNT_SCALE * s

        obj_vp_w = max(200.0, cw - 1459.0)
        obj_vp_h = max(200.0, ch - 100.0)
        legend_w = 930.0 * 1.06
        legend_h = 420.0 * 1.06
        guides = [
            _canvas_rect_to_guide(
                "藏品展示区",
                -425.5003662109375,
                0.0,
                obj_vp_w,
                obj_vp_h,
                s,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "藏品信息区",
                cw * 0.5 - 750.0,
                205.0,
                1120.0,
                620.0,
                s,
                ref_w,
                ref_h,
            ),
            _canvas_rect_to_guide(
                "说明区",
                cw * 0.5 - 113.0 - legend_w * 0.5,
                -ch * 0.5 + 100.0 + legend_h * 0.5,
                legend_w,
                legend_h,
                s,
                ref_w,
                ref_h,
            ),
        ]
        return mount_x, mount_y_bottom, px_per_ui, guides

    # MainMenu (default)
    s = _canvas_scaler_scale(
        ref_w,
        ref_h,
        design_w=REFERENCE_WIDTH,
        design_h=REFERENCE_HEIGHT,
        match_width_or_height=1.0,
        game_scale=True,
        ui_scale=ui_scale,
    )
    cw = ref_w / s
    ch = ref_h / s
    mount_x = ref_w * 0.5
    mount_y_bottom = ref_h * 0.5
    px_per_ui = _MM_BASE_PX_PER_UI_UNIT * s
    guides = [
        _canvas_rect_to_guide(
            "开始 / PLAY",
            cw * 0.5 - _MM_READY_RIGHT_MARGIN,
            -ch * 0.5 + _MM_READY_BOTTOM_CENTER,
            _MM_READY_W,
            _MM_READY_H,
            s,
            ref_w,
            ref_h,
        ),
    ]
    return mount_x, mount_y_bottom, px_per_ui, guides


# Precompute 16:9 UI=1.0 mount baselines and canonical world offsets once at import time.
def _build_canonical_baselines() -> tuple[dict[str, tuple[float, float]], dict[str, float]]:
    local_offsets: dict[str, tuple[float, float]] = {}
    base_ppu_16_9: dict[str, float] = {}
    for sk in SCENE_KEYS:
        mx, my, ppu, _ = _scene_mount_and_scale(sk, REFERENCE_WIDTH, REFERENCE_HEIGHT, 1.0)
        ax, ay = _CANONICAL_ANCHORS_16_9[sk]
        px_per_world = ppu * UI_UNITS_PER_WORLD_UNIT
        local_offsets[sk] = ((ax - mx) / px_per_world, (ay - my) / px_per_world)
        base_ppu_16_9[sk] = ppu
    return local_offsets, base_ppu_16_9


_CANONICAL_MOUNT_LOCAL_OFFSETS, _BASE_PX_PER_UI_UNIT_16_9 = _build_canonical_baselines()


def _extract_mm_compensation_ratio(bundle_metrics: dict[str, Any] | None) -> float:
    if not isinstance(bundle_metrics, dict):
        return 1.0
    if "mm_compensation" in bundle_metrics and "ideal_mm_compensation" in bundle_metrics:
        try:
            comp = float(bundle_metrics["mm_compensation"])
            ideal = float(bundle_metrics["ideal_mm_compensation"])
            if ideal > 1e-6 and comp > 0.0:
                return comp / ideal
        except (TypeError, ValueError):
            pass
    if "mm_compensation_ratio" in bundle_metrics:
        try:
            ratio = float(bundle_metrics["mm_compensation_ratio"])
            if ratio > 1e-6:
                return ratio
        except (TypeError, ValueError):
            pass
    return 1.0


def _extract_scene_entry(
    bundle_metrics: dict[str, Any] | None,
    scene_key: str,
) -> dict[str, Any] | None:
    if not isinstance(bundle_metrics, dict):
        return None
    scenes = bundle_metrics.get("scenes")
    if isinstance(scenes, dict):
        entry = scenes.get(scene_key)
        if isinstance(entry, dict):
            return entry
        for k, v in scenes.items():
            if str(k).casefold() == scene_key.casefold() and isinstance(v, dict):
                return v
    # Also tolerate top-level scene dict for callers passing a direct mapping
    direct = bundle_metrics.get(scene_key)
    if isinstance(direct, dict):
        return direct
    return None


def _effective_scale_from_entry(entry: dict[str, Any] | None) -> float | None:
    if not isinstance(entry, dict):
        return None
    try:
        if "effective_scale_y" in entry and entry["effective_scale_y"] is not None:
            val = abs(float(entry["effective_scale_y"]))
            if val > 1e-4:
                return val
        sy = abs(float(entry.get("orig_local_scale_y", 0.0)))
        cr = abs(float(entry.get("child_scale_y_ratio", 1.0)))
        if cr <= 1e-4:
            cr = 1.0
        eff = sy * cr
        return eff if eff > 1e-4 else None
    except (TypeError, ValueError):
        return None


def compute_scene_projection(
    scene_key: str,
    aspect: str = "16:9",
    ui_scale: float = 1.0,
    bundle_metrics: dict[str, Any] | None = None,
    auto_normalize: bool = True,
) -> dict[str, Any]:
    """Project scene anchor, displacement scale, auto-normalize factor, and UI guides.

    Returns a dictionary containing:
    - ``scene_key``: normalized scene name
    - ``ref_w`` / ``ref_h``: reference viewport dimensions (``ref_h = 2160.0``)
    - ``anchor_x`` / ``anchor_y_bottom``: hero root anchor in ``(ref_w, ref_h)``
    - ``px_per_ui_unit``: reference pixels moved per 1.0 scene offset UI unit
    - ``scale_factor``: combined scene auto-normalize & viewport scale multiplier
    - ``mm_compensation_ratio``: ``mm_compensation / ideal_mm_compensation`` residual ratio
    - ``viewport_aspect``: numeric aspect ratio (``ref_w / ref_h``)
    - ``guides``: list of normalized top-down UI guide dicts ``{"label","x","y","w","h","kind"}``
    """
    norm_scene = _normalize_scene_key(scene_key)
    viewport_aspect = aspect_ratio_value(aspect)
    try:
        clamped_ui_scale = max(0.25, min(2.0, float(ui_scale)))
    except (TypeError, ValueError):
        clamped_ui_scale = 1.0

    ref_h = REFERENCE_HEIGHT
    ref_w = REFERENCE_HEIGHT * viewport_aspect

    mount_x, mount_y_bottom, px_per_ui_unit, guides = _scene_mount_and_scale(
        norm_scene, ref_w, ref_h, clamped_ui_scale
    )
    px_per_world = px_per_ui_unit * UI_UNITS_PER_WORLD_UNIT

    canon_lx, canon_ly = _CANONICAL_MOUNT_LOCAL_OFFSETS[norm_scene]
    anchor_x = mount_x + canon_lx * px_per_world
    anchor_y_bottom = mount_y_bottom + canon_ly * px_per_world

    # Overlay measured per-skin OrigLocalPosition delta (and parent_sign_x) relative to
    # canonical Vanessa baseline. NEVER fall back to (0, 0) when canonical_orig_local_pos
    # is absent, because _CANONICAL_ANCHORS_16_9 already bakes in Vanessa's OrigLocalPosition.
    scene_entry = _extract_scene_entry(bundle_metrics, norm_scene)
    if scene_entry is not None:
        orig_pos = scene_entry.get("orig_local_pos")
        canon_orig = scene_entry.get("canonical_orig_local_pos")
        if (
            isinstance(orig_pos, (list, tuple))
            and len(orig_pos) >= 2
            and isinstance(canon_orig, (list, tuple))
            and len(canon_orig) >= 2
        ):
            try:
                ox = float(orig_pos[0])
                oy = float(orig_pos[1])
                cx0 = float(canon_orig[0])
                cy0 = float(canon_orig[1])
                psign = -1.0 if float(scene_entry.get("parent_sign_x", 1.0)) < 0.0 else 1.0
                canon_psign = (
                    -1.0 if float(scene_entry.get("canonical_parent_sign_x", 1.0)) < 0.0 else 1.0
                )
                anchor_x += (ox * psign - cx0 * canon_psign) * px_per_world
                anchor_y_bottom += (oy - cy0) * px_per_world
            except (TypeError, ValueError):
                pass

    # Compute scene scale_factor matching ScenePlacementAndVfx.cs auto_normalize + viewport scale (R3/R5)
    base_ppu_16_9 = _BASE_PX_PER_UI_UNIT_16_9[norm_scene]
    viewport_scale_ratio = px_per_ui_unit / base_ppu_16_9 if base_ppu_16_9 > 1e-6 else 1.0

    if norm_scene == "MainMenu":
        norm_scale = 1.0
    else:
        mm_scale: float | None = None
        if isinstance(bundle_metrics, dict):
            mm_entry = _extract_scene_entry(bundle_metrics, "MainMenu")
            mm_scale = _effective_scale_from_entry(mm_entry)
            if mm_scale is None and bundle_metrics.get("bundle_mm_scale") is not None:
                try:
                    cand = abs(float(bundle_metrics["bundle_mm_scale"]))
                    if cand > 0.01:
                        mm_scale = cand
                except (TypeError, ValueError):
                    pass
        scene_scale = _effective_scale_from_entry(scene_entry)

        if mm_scale is not None and mm_scale > 0.01 and scene_scale is not None and scene_scale > 0.01:
            raw_relative = scene_scale / mm_scale
        else:
            raw_relative = _CANONICAL_SCENE_SCALE_RATIOS.get(norm_scene, 1.0)

        if auto_normalize:
            inv_ratio = 1.0 / raw_relative if raw_relative > 1e-6 else 1.0
            if abs(inv_ratio - 1.0) > 0.01:
                base_mult = max(
                    AUTO_NORMALIZE_MIN_MULT, min(AUTO_NORMALIZE_MAX_MULT, inv_ratio)
                )
            else:
                base_mult = 1.0
            norm_scale = raw_relative * base_mult
        else:
            norm_scale = raw_relative

    scale_factor = norm_scale * viewport_scale_ratio
    mm_compensation_ratio = _extract_mm_compensation_ratio(bundle_metrics)

    return {
        "scene_key": norm_scene,
        "ref_w": ref_w,
        "ref_h": ref_h,
        "anchor_x": anchor_x,
        "anchor_y_bottom": anchor_y_bottom,
        "px_per_ui_unit": px_per_ui_unit,
        "scale_factor": scale_factor,
        "mm_compensation_ratio": mm_compensation_ratio,
        "viewport_aspect": viewport_aspect,
        "guides": guides,
    }
