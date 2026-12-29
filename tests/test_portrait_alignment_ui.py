#!/usr/bin/env python3
"""Headless unit tests for R1/R3/R4/R5/R7/R8/R9/R10 preview & static standing alignment."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import customtkinter as ctk
from PIL import Image

from core import portrait_frame as pf
from core.spine_static_preview import PreviewMetrics
from ui import settings_dialog as settings_mod


def _make_marker_rgba(
    size: tuple[int, int],
    *,
    fill: tuple[int, int, int, int] = (200, 80, 60, 255),
) -> Image.Image:
    return Image.new("RGBA", size, fill)


@dataclass
class _FakePack:
    pack_id: str = "pack.align.ui"
    name: str = "对齐测试皮肤"
    deployed: bool = False


def _make_placement(
    tmp_dir: Path,
    *,
    has_spine: bool = True,
    has_portrait: bool = True,
    has_standing: bool = False,
    live_portrait_enabled: bool = True,
    scene_placements: dict | None = None,
    scene_metrics: dict | None = None,
) -> dict:
    portrait_path = tmp_dir / "portrait.png"
    bg_path = tmp_dir / "portrait_bg.png"
    standing_path = tmp_dir / "standing.png"
    _make_marker_rgba((512, 512), fill=(210, 120, 40, 255)).save(portrait_path)
    _make_marker_rgba((512, 512), fill=(30, 50, 90, 255)).save(bg_path)
    _make_marker_rgba((400, 800), fill=(90, 190, 140, 255)).save(standing_path)
    payload = {
        "has_spine": has_spine,
        "has_portrait": has_portrait,
        "has_standing": has_standing,
        "live_portrait_enabled": live_portrait_enabled,
        "spine": {
            "root_x_offset": 0.0,
            "root_y_offset": 0.0,
            "scale_multiplier": 1.0,
            "animation": "Idle",
            "pvp_animation": "",
        },
        "spine_default": {
            "root_x_offset": 0.0,
            "root_y_offset": 0.0,
            "scale_multiplier": 1.0,
            "animation": "Idle",
            "pvp_animation": "",
        },
        "scene_placements": scene_placements or {},
        "scene_placements_default": {},
        "scene_auto_normalize": True,
        "portrait": {
            "offset_x": 0.0,
            "offset_y": 0.0,
            "scale": 1.0,
            "pop_out_top": True,
            "default_pop_out_top": True,
        },
        "portrait_path": str(portrait_path) if has_portrait else None,
        "portrait_background_path": str(bg_path) if has_portrait else None,
        "standing": {"offset_x": 0.0, "offset_y": 0.0, "scale": 1.0},
        "standing_path": str(standing_path) if has_standing else None,
    }
    if scene_metrics is not None:
        payload["scene_metrics"] = scene_metrics
    return payload


class TestStandingTransformAndPreviewR9(unittest.TestCase):
    """R9: uniform_offset, expand_canvas, and 16:9 MainMenu-aligned standing preview."""

    def setUp(self) -> None:
        pf.clear_portrait_frame_caches()

    def test_uniform_offset_moves_non_square_standing_art_isotropically(self) -> None:
        # 400x800 non-square canvas with a single bright dot in the center
        src = Image.new("RGBA", (400, 800), (0, 0, 0, 0))
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                src.putpixel((200 + dx, 400 + dy), (255, 40, 40, 255))

        out = pf.transform_image_on_canvas(
            src,
            offset_x=128.0,
            offset_y=-128.0,
            scale=1.0,
            anchor=(0.5, 1.0),
            uniform_offset=True,
            expand_canvas=False,
        )
        self.assertEqual(out.size, (400, 800))
        # Expected shift on both axes = 128 * (800 / 1024) = 100 px
        bbox = out.getbbox()
        self.assertIsNotNone(bbox)
        cx = (bbox[0] + bbox[2] - 1) / 2.0
        cy = (bbox[1] + bbox[3] - 1) / 2.0
        self.assertAlmostEqual(cx, 300.0, delta=1.0)
        self.assertAlmostEqual(cy, 300.0, delta=1.0)

        # Default uniform_offset=False preserves legacy per-axis scaling (X: 50px, Y: 100px)
        legacy = pf.transform_image_on_canvas(
            src,
            offset_x=128.0,
            offset_y=-128.0,
            scale=1.0,
            anchor=(0.5, 1.0),
        )
        lbbox = legacy.getbbox()
        self.assertIsNotNone(lbbox)
        self.assertAlmostEqual((lbbox[0] + lbbox[2] - 1) / 2.0, 250.0, delta=1.0)
        self.assertAlmostEqual((lbbox[1] + lbbox[3] - 1) / 2.0, 300.0, delta=1.0)

    def test_expand_canvas_prevents_head_clipping_and_preserves_bottom_anchor_and_cap(self) -> None:
        src = _make_marker_rgba((400, 600), fill=(40, 220, 120, 255))
        expanded = pf.transform_image_on_canvas(
            src,
            offset_x=0.0,
            offset_y=0.0,
            scale=1.5,
            anchor=(0.5, 1.0),
            uniform_offset=True,
            expand_canvas=True,
        )
        # 400*1.5=600, 600*1.5=900; no clipping and feet stay flush at bottom edge
        self.assertEqual(expanded.size, (600, 900))
        bbox = expanded.getbbox()
        self.assertEqual(bbox, (0, 0, 600, 900))

        # Upward shift should expand upward without cutting the top edge
        shifted_up = pf.transform_image_on_canvas(
            src,
            offset_x=0.0,
            offset_y=-128.0,
            scale=1.0,
            anchor=(0.5, 1.0),
            uniform_offset=True,
            expand_canvas=True,
        )
        # 128 * (600 / 1024) = 75 px upward expansion
        self.assertEqual(shifted_up.size, (400, 675))
        self.assertEqual(shifted_up.getbbox(), (0, 0, 400, 600))

        # Extreme scale is capped at max(cw, ch) * 2 = 1200 to bound memory
        capped = pf.transform_image_on_canvas(
            src,
            offset_x=0.0,
            offset_y=0.0,
            scale=3.5,
            anchor=(0.5, 1.0),
            uniform_offset=True,
            expand_canvas=True,
        )
        self.assertLessEqual(capped.width, 1200)
        self.assertLessEqual(capped.height, 1200)

    def test_transform_standing_file_in_place_defaults_and_kwargs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "standing.png"
            _make_marker_rgba((300, 500), fill=(180, 90, 220, 255)).save(p)
            changed = pf.transform_standing_file_in_place(
                p, offset_x=0.0, offset_y=0.0, scale=1.4, uniform_offset=True, expand_canvas=True
            )
            self.assertTrue(changed)
            with Image.open(p) as out:
                self.assertEqual(out.size, (420, 700))

    def test_render_standing_preview_16_9_metrics_and_pixel_accurate_offset(self) -> None:
        src = Image.new("RGBA", (400, 800), (0, 0, 0, 0))
        # Solid red square in the center of the standing canvas
        for x in range(180, 220):
            for y in range(380, 420):
                src.putpixel((x, y), (255, 0, 0, 255))
        bg = _make_marker_rgba((640, 360), fill=(20, 30, 50, 255))

        m0: dict = {}
        img0 = pf.render_standing_preview(
            src,
            offset_x=0.0,
            offset_y=0.0,
            scale=1.0,
            preview_size=(640, 400),
            background_image=bg,
            show_guides=False,
            metrics_out=m0,
        )
        self.assertEqual(img0.size, (640, 400))
        self.assertEqual((m0["vw"], m0["vh"]), (640, 360))
        px_per_unit = float(m0["px_per_offset_unit"])
        self.assertGreater(px_per_unit, 0.0)
        self.assertAlmostEqual(img0.info["px_per_offset_unit"], px_per_unit, places=6)

        # Shift by +200 X, -100 Y and verify actual pixel shift matches px_per_offset_unit
        m1: dict = {}
        img1 = pf.render_standing_preview(
            src,
            offset_x=200.0,
            offset_y=-100.0,
            scale=1.0,
            preview_size=(640, 400),
            background_image=bg,
            show_guides=False,
            metrics_out=m1,
        )

        def _red_centroid(im: Image.Image) -> tuple[float, float]:
            px = im.load()
            xs, ys = [], []
            for y in range(im.height):
                for x in range(im.width):
                    r, g, b, _a = px[x, y]
                    if r > 200 and g < 60 and b < 60:
                        xs.append(x)
                        ys.append(y)
            self.assertTrue(xs, "Expected red marker pixels in rendered standing preview")
            return sum(xs) / len(xs), sum(ys) / len(ys)

        x0, y0 = _red_centroid(img0)
        x1, y1 = _red_centroid(img1)
        self.assertAlmostEqual(x1 - x0, 200.0 * px_per_unit, delta=1.5)
        self.assertAlmostEqual(y1 - y0, -100.0 * px_per_unit, delta=1.5)

        # Standing background cache hit check
        stats = pf.get_portrait_frame_cache_stats()
        self.assertGreaterEqual(stats["bg_hits"], 1)


class TestSettingsDialogAlignmentWithTk(unittest.TestCase):
    """R1/R3/R4/R5/R7/R8/R9/R10 integration tests for SkinSettingsDialog."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.root = ctk.CTk()
        self.root.withdraw()

    def tearDown(self) -> None:
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def _make_dialog(
        self,
        placement: dict,
        *,
        service: MagicMock | None = None,
    ) -> settings_mod.SkinSettingsDialog:
        svc = service or MagicMock()
        svc.set_scene_auto_normalize.return_value = False
        with patch.object(
            settings_mod.SkinSettingsDialog, "_load_spine_async", lambda _self: None
        ):
            dlg = settings_mod.SkinSettingsDialog(
                self.root,
                svc,
                _FakePack(),
                placement,
                voice_data={"voices": [], "slots": []},
                on_saved=lambda: None,
            )
        dlg.withdraw()
        return dlg

    def _attach_fake_spine_gl(self, dlg: settings_mod.SkinSettingsDialog) -> list[dict]:
        calls: list[dict] = []

        class _FakeRuntime:
            slots_setup = [{"name": "body"}, {"name": "head"}]

            def evaluate_frame(self, anim, elapsed, loop=True, allowed_slots=None):
                return {"anim": anim, "elapsed": elapsed, "allowed_slots": allowed_slots}

        class _FakeGL:
            def set_background(self, _img):
                pass

            def set_custom_background(self, _img):
                pass

            def close(self):
                pass

            def render_viewport(
                self,
                evaluated,
                width,
                height,
                *,
                root_screen_x,
                root_screen_y,
                pixels_per_spine_unit,
                bg_rect,
                use_custom_bg=False,
                copy=True,
            ):
                calls.append(
                    {
                        "width": width,
                        "height": height,
                        "root_screen_x": root_screen_x,
                        "root_screen_y": root_screen_y,
                        "ppu": pixels_per_spine_unit,
                        "bg_rect": bg_rect,
                        "use_custom_bg": use_custom_bg,
                    }
                )
                return Image.new("RGBA", (width, height), (20, 24, 32, 255))

        dlg.spine_loading = False
        dlg.spine_runtime = _FakeRuntime()
        dlg._gl_renderer = _FakeGL()
        dlg.spine_metrics = PreviewMetrics(
            skeleton_data_scale=0.01,
            reference_pixels_per_spine_unit=1.0,
        )
        dlg._live_portrait_rule = {
            "animation": "Idle",
            "rx_norm": 0.5,
            "ry_norm": 0.5,
            "ppu_norm": 0.001,
        }
        return calls

    def test_r1_r3_r5_r8_scene_projection_aspect_ui_scale_auto_norm_and_overlay_cache(self) -> None:
        placement = _make_placement(
            self.tmp_dir,
            has_spine=True,
            has_portrait=True,
            scene_metrics={
                "mm_compensation": 2.5,
                "ideal_mm_compensation": 3.125,  # ratio = 0.8
                "scenes": {
                    "MainMenu": {"orig_local_scale_y": 1.0, "orig_local_pos": [0.0, 0.0, 0.0]},
                    "EndOfDayScreen": {
                        "orig_local_scale_y": 1.5,
                        "orig_local_pos": [0.0, 0.0, 0.0],
                    },
                },
            },
        )
        dlg = self._make_dialog(placement)
        try:
            calls = self._attach_fake_spine_gl(dlg)

            # Switch to EndOfDayScreen and compare auto_normalize=True vs False (R5)
            dlg._on_scene_changed("进入下一日")
            dlg.scene_auto_normalize_var.set(True)
            dlg._build_spine_frame(800, 450)
            norm_call = calls[-1]
            norm_proj = dict(dlg._last_scene_projection or {})

            dlg.scene_auto_normalize_var.set(False)
            dlg._on_auto_norm_toggled()
            dlg._build_spine_frame(800, 450)
            raw_call = calls[-1]
            raw_proj = dict(dlg._last_scene_projection or {})

            self.assertNotAlmostEqual(
                norm_proj["scale_factor"], raw_proj["scale_factor"], places=3
            )
            self.assertNotAlmostEqual(norm_call["ppu"], raw_call["ppu"], places=3)
            # Clamped mm_compensation ratio (0.8) must propagate into projection & rendered PPU
            self.assertAlmostEqual(norm_proj["mm_compensation_ratio"], 0.8, places=3)

            # Aspect ratio change 16:9 -> 21:9 dynamically updates viewport bg_rect (R3)
            dlg.preview_aspect_var.set("21:9")
            dlg._build_spine_frame(840, 450)
            wide_rect = calls[-1]["bg_rect"]
            self.assertEqual((wide_rect[2], wide_rect[3]), (840, 360))

            # UI scale change affects PvpScreen px_per_ui_unit but NOT EndOfDayScreen (R3)
            dlg.preview_aspect_var.set("16:9")
            dlg.preview_ui_scale_var.set("100%")
            dlg._on_scene_changed("进入下一日")
            dlg._build_spine_frame(800, 450)
            eod_100 = dlg._spine_px_per_ui_unit
            dlg.preview_ui_scale_var.set("75%")
            dlg._build_spine_frame(800, 450)
            eod_75 = dlg._spine_px_per_ui_unit
            self.assertAlmostEqual(eod_100, eod_75, places=3)

            dlg._on_scene_changed("对战开始(PvP)")
            dlg.preview_ui_scale_var.set("100%")
            dlg._build_spine_frame(800, 450)
            pvp_100 = dlg._spine_px_per_ui_unit
            dlg.preview_ui_scale_var.set("75%")
            dlg._build_spine_frame(800, 450)
            pvp_75 = dlg._spine_px_per_ui_unit
            self.assertLess(pvp_75, pvp_100)

            # Drag step on PvpScreen uses exact frame_scale * px_per_ui_unit (R1/R3)
            dlg.scene_placements["PvpScreen"]["offset_x"] = 0.0
            dlg.scene_placements["PvpScreen"]["offset_y"] = 0.0
            dlg._on_drag_start(SimpleNamespace(x=100, y=100))
            dlg._on_drag_move(SimpleNamespace(x=150, y=60))
            expected_dx = round(50.0 / (dlg._spine_canvas_scale * pvp_75), 1)
            expected_dy = round(40.0 / (dlg._spine_canvas_scale * pvp_75), 1)
            self.assertAlmostEqual(
                dlg.scene_placements["PvpScreen"]["offset_x"], expected_dx, places=1
            )
            self.assertAlmostEqual(
                dlg.scene_placements["PvpScreen"]["offset_y"], expected_dy, places=1
            )
            dlg._on_drag_end(SimpleNamespace())

            # Overlay cache key distinguishes (scene_key, aspect, ui_scale, display_w, display_h) (R8)
            dlg._scene_overlay_cache.clear()
            ov_16_9 = dlg._get_scene_reference_overlay(
                "PvpScreen", 640, 360, aspect="16:9", ui_scale=1.0
            )
            ov_16_9_hit = dlg._get_scene_reference_overlay(
                "PvpScreen", 640, 360, aspect="16:9", ui_scale=1.0
            )
            ov_75 = dlg._get_scene_reference_overlay(
                "PvpScreen", 640, 360, aspect="16:9", ui_scale=0.75
            )
            ov_21_9 = dlg._get_scene_reference_overlay(
                "PvpScreen", 640, 360, aspect="21:9", ui_scale=1.0
            )
            self.assertIs(ov_16_9, ov_16_9_hit)
            self.assertIsNot(ov_16_9, ov_75)
            self.assertIsNot(ov_16_9, ov_21_9)
            self.assertEqual(len(dlg._scene_overlay_cache), 3)
        finally:
            dlg.destroy()

    def test_r4_base_overlay_mainmenu_and_unit_hints(self) -> None:
        placement = _make_placement(
            self.tmp_dir,
            has_spine=True,
            has_portrait=True,
            scene_placements={
                "MainMenu": {
                    "offset_x": 100.0,
                    "offset_y": -50.0,
                    "scale_multiplier": 1.25,
                }
            },
        )
        dlg = self._make_dialog(placement)
        try:
            calls = self._attach_fake_spine_gl(dlg)
            # Defaults to checked on __base__
            self.assertTrue(bool(dlg.base_overlay_mainmenu_var.get()))
            self.assertIn("全局基准：骨骼坐标 px", dlg.coord_unit_hint.cget("text"))

            dlg._build_spine_frame(800, 450)
            with_overlay = calls[-1]

            dlg.base_overlay_mainmenu_var.set(False)
            dlg._on_base_overlay_toggled()
            dlg._build_spine_frame(800, 450)
            pure_base = calls[-1]

            self.assertGreater(with_overlay["root_screen_x"], pure_base["root_screen_x"])
            self.assertGreater(with_overlay["root_screen_y"], pure_base["root_screen_y"])
            self.assertAlmostEqual(with_overlay["ppu"] / pure_base["ppu"], 1.25, places=3)

            # Switching to a specific scene updates the unit hint to scene offset units
            dlg._on_scene_changed("主界面")
            self.assertIn("分场景：场景偏移单位", dlg.coord_unit_hint.cget("text"))
        finally:
            dlg.destroy()

    def test_r7_live_portrait_disabled_shows_static_preview_and_pop_out_checkbox(self) -> None:
        placement = _make_placement(
            self.tmp_dir,
            has_spine=True,
            has_portrait=True,
            live_portrait_enabled=False,
        )
        dlg = self._make_dialog(placement)
        try:
            calls = self._attach_fake_spine_gl(dlg)
            dlg._portrait_src = _make_marker_rgba((512, 512), fill=(220, 120, 40, 255))
            dlg._switch_tab(dlg.TAB_PORTRAIT)

            # Even with Spine runtime/GL/rule loaded, live_portrait_enabled=False forces static portrait
            self.assertFalse(dlg._has_live_spine_portrait())
            self.assertEqual(dlg.chk_portrait_pop_out.winfo_manager(), "grid")
            self.assertEqual(dlg.btn_toggle_play.winfo_manager(), "")

            calls.clear()
            frame = dlg._build_portrait_frame(420, 420)
            self.assertEqual(frame.size, (420, 420))
            self.assertEqual(len(calls), 0, "Static portrait fallback must not invoke live GL renderer")

            # Re-enabling live portrait via toggle hides pop-out checkbox and restores live GL portrait
            dlg.live_portrait_var.set(True)
            dlg._on_live_portrait_toggled()
            self.assertTrue(dlg._has_live_spine_portrait())
            self.assertEqual(dlg.chk_portrait_pop_out.winfo_manager(), "")
            self.assertEqual(dlg.btn_toggle_play.winfo_manager(), "grid")

            frame_live = dlg._build_portrait_frame(420, 420)
            self.assertEqual(frame_live.size, (420, 420))
            self.assertEqual(len(calls), 1)
        finally:
            dlg.destroy()

    def test_r9_r10_standing_tab_drag_precision_and_scale_bounds(self) -> None:
        placement = _make_placement(
            self.tmp_dir,
            has_spine=False,
            has_portrait=True,
            has_standing=True,
        )
        dlg = self._make_dialog(placement)
        try:
            # Verify slider bounds aligned to [0.15, 5.0] (expanded range)
            self.assertAlmostEqual(float(dlg.slider_scale.cget("from_")), 0.15, places=3)
            self.assertAlmostEqual(float(dlg.slider_scale.cget("to")), 5.0, places=3)

            # Portrait tab: manual entry accepts [0.15, 5.0] and ±1500 offsets, clamps outside range
            dlg._switch_tab(dlg.TAB_PORTRAIT)
            self.assertAlmostEqual(float(dlg.slider_x.cget("from_")), -1500.0, places=1)
            self.assertAlmostEqual(float(dlg.slider_x.cget("to")), 1500.0, places=1)
            dlg.val_scale_var.set("5.0")
            dlg._commit_numeric_entry("scale")
            self.assertAlmostEqual(dlg.portrait_scale, 5.0, places=3)
            dlg.val_scale_var.set("0.15")
            dlg._commit_numeric_entry("scale")
            self.assertAlmostEqual(dlg.portrait_scale, 0.15, places=3)
            dlg.val_scale_var.set("6.2")
            dlg._commit_numeric_entry("scale")
            self.assertAlmostEqual(dlg.portrait_scale, 5.0, places=3)
            dlg.val_scale_var.set("0.05")
            dlg._commit_numeric_entry("scale")
            self.assertAlmostEqual(dlg.portrait_scale, 0.15, places=3)

            # Standing tab: render 16:9 preview, verify exact 1:1 drag step & scale range
            dlg._standing_src = _make_marker_rgba((400, 800), fill=(90, 190, 140, 255))
            dlg._switch_tab(dlg.TAB_STANDING)
            dlg.val_scale_var.set("5.0")
            dlg._commit_numeric_entry("scale")
            self.assertAlmostEqual(dlg.standing_scale, 5.0, places=3)
            dlg.val_scale_var.set("0.15")
            dlg._commit_numeric_entry("scale")
            self.assertAlmostEqual(dlg.standing_scale, 0.15, places=3)

            dlg.standing_x, dlg.standing_y, dlg.standing_scale = 0.0, 0.0, 1.0
            frame = dlg._build_standing_frame(640, 400)
            self.assertEqual(frame.size, (640, 400))
            px_per_unit = dlg._standing_px_per_offset_unit
            self.assertGreater(px_per_unit, 0.0)

            dlg._on_drag_start(SimpleNamespace(x=200, y=200))
            dlg._on_drag_move(SimpleNamespace(x=264, y=168))
            self.assertAlmostEqual(dlg.standing_x, round(64.0 / px_per_unit, 1), places=1)
            self.assertAlmostEqual(dlg.standing_y, round(-32.0 / px_per_unit, 1), places=1)
            dlg._on_drag_end(SimpleNamespace())
        finally:
            dlg.destroy()

    def test_expanded_spine_bounds_center_button_ref_ui_toggle_and_overflow_dim(self) -> None:
        placement = _make_placement(
            self.tmp_dir,
            has_spine=True,
            has_portrait=True,
            has_standing=False,
        )
        dlg = self._make_dialog(placement)
        try:
            dlg._switch_tab(dlg.TAB_SPINE)
            # Spine sliders span [-2500, 2500]
            self.assertAlmostEqual(float(dlg.slider_x.cget("from_")), -2500.0, places=1)
            self.assertAlmostEqual(float(dlg.slider_x.cget("to")), 2500.0, places=1)

            dlg._on_scene_changed("旅程结算")
            self.assertEqual(dlg.spine_scene, "EndOfGameScreen")

            # Wide pose image overflowing outside the 16:9 viewport when placed far left
            dlg.spine_metrics = SimpleNamespace(reference_pixels_per_spine_unit=1.0)
            dlg.spine_pose = SimpleNamespace(
                image=Image.new("RGBA", (1200, 1200), (255, 80, 80, 255)),
                pixels_per_spine_unit=1.0,
                min_x=-600.0,
                max_y=600.0,
            )
            dlg.spine_x = -800.0
            dlg.spine_y = 0.0
            dlg.spine_scale = 1.0
            dlg._gl_renderer = None
            dlg.spine_loading = False
            dlg.spine_error = None

            # Use a tall canvas (800x700) so 16:9 viewport (800x450) leaves top/bottom letterbox (oy=125)
            dlg.show_reference_ui_var.set(False)
            frame_no_ref = dlg._build_spine_frame(800, 700)
            # Top letterbox pixel should be heavily dimmed compared to pure bright red (255, 80, 80)
            r_out, g_out, b_out, _a_out = frame_no_ref.getpixel((400, 40))
            self.assertLess(r_out, 100)
            # Inside viewport center area should show reference-free frame (no overlay difference)
            dlg.show_reference_ui_var.set(True)
            frame_with_ref = dlg._build_spine_frame(800, 700)
            self.assertNotEqual(frame_no_ref.tobytes(), frame_with_ref.tobytes())

            # Test "居中到画面" button moves EndOfGameScreen character root exactly to ref_w / 2
            from core.scene_layout_model import compute_scene_projection
            dlg.spine_x = 0.0
            dlg._center_current_scene()
            proj = compute_scene_projection(
                "EndOfGameScreen",
                aspect=dlg._get_preview_aspect(),
                ui_scale=dlg._get_preview_ui_scale(),
                bundle_metrics=dlg._scene_metrics,
                auto_normalize=bool(dlg.scene_auto_normalize_var.get()),
            )
            scfg = dlg.scene_placements["EndOfGameScreen"]
            final_x = float(proj["anchor_x"]) + scfg["offset_x"] * float(proj["px_per_ui_unit"])
            self.assertAlmostEqual(final_x, float(proj["ref_w"]) * 0.5, delta=1.5)
            self.assertAlmostEqual(scfg["offset_y"], 0.0, places=1)
        finally:
            dlg.destroy()


if __name__ == "__main__":
    unittest.main()
