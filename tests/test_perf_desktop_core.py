#!/usr/bin/env python3
"""Headless unit tests for P0 desktop core caching, rendering, LRU bounds, and non-blocking UI."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import wave
from collections import OrderedDict
from pathlib import Path
from unittest.mock import MagicMock, patch

LITE_ROOT = Path(__file__).resolve().parents[1]
if str(LITE_ROOT) not in sys.path:
    sys.path.insert(0, str(LITE_ROOT))
if str(LITE_ROOT / "core") not in sys.path:
    sys.path.insert(0, str(LITE_ROOT / "core"))

from PIL import Image, ImageChops, ImageDraw

import app as lite_app
import core.lite_service as lite_service_mod
import core.voice_catalog as voice_catalog
from core.lite_service import LiteSkinService, PackInfo
from ui.animations import LoadingRingOverlay, render_spinner_frames_pil
from ui.card_render import (
    compose_framed_skin_tile,
    compose_selection_overlay_pil,
    hex_to_rgba,
    render_hero_slot_watermark_pil,
    render_skin_tile_core_pil,
)


def _write_wav(path: Path, *, frames: int = 2205, rate: int = 22050) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)


def _create_synthetic_workspace(
    ws_root: Path,
    *,
    folder: str,
    pack_id: str,
    name: str,
    sha256: str,
    wav_count: int = 3,
) -> Path:
    ws_dir = ws_root / folder
    (ws_dir / "assets").mkdir(parents=True, exist_ok=True)
    (ws_dir / "audio").mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (64, 64), (40, 120, 210, 255)).save(
        ws_dir / "assets" / "portrait_small.png", format="PNG"
    )
    for i in range(wav_count):
        _write_wav(ws_dir / "audio" / f"line_{i:02d}.wav")

    audio_manifest = {
        "schema_version": 1,
        "routes": [
            {
                "logical_slot": "Hit_React.default",
                "variants": [{"file": "audio/line_00.wav"}],
            }
        ],
    }
    (ws_dir / "audio-manifest.json").write_text(
        json.dumps(audio_manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    studio = {
        "schema_version": 1,
        "pack": {"id": pack_id, "name": name, "version": "1.0.0"},
        "target": {"hero": "Vanessa", "skin": "Skin_VAN_01/A"},
        "visual_slots": {"portrait_small": "assets/portrait_small.png"},
        "audio_manifest": "audio-manifest.json",
        "source_zip_sha256": sha256,
    }
    (ws_dir / "studio.json").write_text(
        json.dumps(studio, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return ws_dir


def _reference_watermark_pil_nested_loop(
    path: Path,
    *,
    width: int = 92,
    height: int = 64,
    bg_hex: str = "#0F141D",
    border_hex: str = "#3B4C66",
    outer_bg_hex: str = "#131822",
    border_width: int = 2,
    corner_radius: int = 9,
    max_alpha: float = 0.42,
) -> Image.Image:
    """Reference implementation matching the original nested Python pixel loop."""
    ss = 4
    cw, ch = width * ss, height * ss
    bw = max(ss, int(round((border_width - 0.25) * ss)))
    r_out = corner_radius * ss
    r_in = max(1, r_out - bw)
    inner_h = max(1, ch - bw * 2)

    canvas = Image.new("RGBA", (cw, ch), hex_to_rgba(outer_bg_hex, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((-r_out * 2, 0, cw - 1, ch - 1), radius=r_out, fill=hex_to_rgba(border_hex, 255))
    inner_right = cw - 1 - bw
    inner_bottom = ch - 1 - bw
    draw.rounded_rectangle((-r_in * 2, bw, inner_right, inner_bottom), radius=r_in, fill=hex_to_rgba(bg_hex, 255))

    sq = inner_h
    with Image.open(path) as raw:
        src_rgba = raw.convert("RGBA")
        sw, sh = src_rgba.size
        if sw != sh:
            side = min(sw, sh)
            src_rgba = src_rgba.crop(((sw - side) // 2, (sh - side) // 2, (sw - side) // 2 + side, (sh - side) // 2 + side))
        avatar = src_rgba.resize((sq, sq), Image.Resampling.LANCZOS)

    layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    ox = (cw - bw) - sq
    layer.paste(avatar, (ox, bw))

    grad = Image.new("L", (cw, ch), 0)
    gp = grad.load()
    fade_start = max(0, ox)
    fade_end = min(cw - bw, ox + int(sq * 0.46))
    span = max(1, fade_end - fade_start)
    for x in range(fade_start, cw - bw + 1):
        t = min(1.0, (x - fade_start) / span)
        t = t * t * (3.0 - 2.0 * t)
        a = int(round(255 * max_alpha * t))
        for y in range(bw, ch - bw):
            gp[x, y] = a

    inner_mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(inner_mask).rounded_rectangle((-r_in * 2, bw, inner_right, inner_bottom), radius=r_in, fill=255)
    combined_mask = ImageChops.multiply(layer.getchannel("A"), ImageChops.multiply(grad, inner_mask))
    layer.putalpha(combined_mask)
    canvas.alpha_composite(layer)

    border_ring = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(border_ring).rounded_rectangle((-r_out * 2, 0, cw - 1, ch - 1), radius=r_out, fill=255)
    ImageDraw.Draw(border_ring).rounded_rectangle((-r_in * 2, bw, inner_right, inner_bottom), radius=r_in, fill=0)
    border_layer = Image.new("RGBA", (cw, ch), hex_to_rgba(border_hex, 255))
    canvas.paste(border_layer, (0, 0), border_ring)
    return canvas.resize((width * 2, height * 2), Image.Resampling.LANCZOS)


class VoiceCatalogCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        voice_catalog.invalidate_pack_voice_cache(None)

    def tearDown(self) -> None:
        voice_catalog.invalidate_pack_voice_cache(None)
        self._tmp.cleanup()

    def test_count_and_discover_cache_hit_and_mtime_invalidation(self) -> None:
        pack_a = self.tmp_path / "pack_a"
        pack_b = self.tmp_path / "pack_b"
        for i in range(4):
            _write_wav(pack_a / "audio" / f"a_{i}.wav")
        _write_wav(pack_a / "audio" / "nested" / "sub_0.wav")
        _write_wav(pack_a / "audio" / "_normalized" / "ignored.wav")
        _write_wav(pack_b / "audio" / "b_0.wav")

        # 1. count_pack_voices caches on first call and skips scan on second call
        self.assertEqual(voice_catalog.count_pack_voices(pack_a), 5)
        self.assertEqual(voice_catalog.count_pack_voices(pack_b), 1)
        with patch.object(
            voice_catalog,
            "_scan_voice_library_wavs",
            side_effect=AssertionError("expected count cache hit"),
        ):
            self.assertEqual(voice_catalog.count_pack_voices(pack_a), 5)
            self.assertEqual(voice_catalog.count_pack_voices(pack_b), 1)

        # 2. Adding a WAV inside nested subdir automatically invalidates via tracked dir mtime
        time.sleep(0.01)
        _write_wav(pack_a / "audio" / "nested" / "sub_1.wav")
        self.assertEqual(voice_catalog.count_pack_voices(pack_a), 6)

        # 3. discover_pack_voices caches results and avoids repeated wave.open()
        items_first = voice_catalog.discover_pack_voices(pack_a)
        self.assertEqual(len(items_first), 6)
        with (
            patch.object(
                voice_catalog,
                "_scan_voice_library_wavs",
                side_effect=AssertionError("expected discover cache hit"),
            ),
            patch.object(
                voice_catalog.wave,
                "open",
                side_effect=AssertionError("expected zero wave.open on cache hit"),
            ),
        ):
            items_second = voice_catalog.discover_pack_voices(pack_a)
            self.assertEqual(items_second, items_first)
            self.assertIsNot(items_second, items_first)

        # 4. Adding one more WAV only calls wave.open for the brand-new file (existing durations stay cached)
        time.sleep(0.01)
        new_wav = pack_a / "audio" / "a_new.wav"
        _write_wav(new_wav, frames=4410)
        opened_paths: list[str] = []
        orig_wave_open = voice_catalog.wave.open

        def _counting_wave_open(fp, *args, **kwargs):
            opened_paths.append(str(fp))
            return orig_wave_open(fp, *args, **kwargs)

        with patch.object(voice_catalog.wave, "open", side_effect=_counting_wave_open):
            items_third = voice_catalog.discover_pack_voices(pack_a)
        self.assertEqual(len(items_third), 7)
        self.assertEqual(len(opened_paths), 1)
        self.assertTrue(opened_paths[0].endswith("a_new.wav"))

        # 5. Precise single-pack invalidation only evicts pack_a, keeping pack_b hot
        voice_catalog.invalidate_pack_voice_cache(pack_a)
        with patch.object(
            voice_catalog,
            "_scan_voice_library_wavs",
            side_effect=AssertionError("pack_b should still be cached"),
        ):
            self.assertEqual(voice_catalog.count_pack_voices(pack_b), 1)

        with patch.object(
            voice_catalog,
            "_scan_voice_library_wavs",
            wraps=voice_catalog._scan_voice_library_wavs,
        ) as spy_scan:
            self.assertEqual(voice_catalog.count_pack_voices(pack_a), 7)
            self.assertEqual(spy_scan.call_count, 1)


class LiteServiceCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._prev_env = os.environ.get("BAZAAR_SKIN_LITE_DATA_DIR")
        os.environ["BAZAAR_SKIN_LITE_DATA_DIR"] = self._tmp.name
        voice_catalog.invalidate_pack_voice_cache(None)
        self.ws_root = self.tmp_path / "workspaces"
        self.ws_root.mkdir(parents=True, exist_ok=True)
        self.ws_a = _create_synthetic_workspace(
            self.ws_root,
            folder="pack_a",
            pack_id="pack.a",
            name="Pack Alpha",
            sha256="a" * 64,
            wav_count=3,
        )
        self.ws_b = _create_synthetic_workspace(
            self.ws_root,
            folder="pack_b",
            pack_id="pack.b",
            name="Pack Beta",
            sha256="b" * 64,
            wav_count=2,
        )
        self.service = LiteSkinService()

    def tearDown(self) -> None:
        from core.app_logging import close_logger

        close_logger()
        voice_catalog.invalidate_pack_voice_cache(None)
        if self._prev_env is None:
            os.environ.pop("BAZAAR_SKIN_LITE_DATA_DIR", None)
        else:
            os.environ["BAZAAR_SKIN_LITE_DATA_DIR"] = self._prev_env
        self._tmp.cleanup()

    def test_workspace_and_pack_info_cache_hit_and_hash_reuse(self) -> None:
        # First list_packs loads both workspaces from disk
        packs1 = self.service.list_packs()
        self.assertEqual([p.pack_id for p in packs1], ["pack.a", "pack.b"])
        self.assertEqual(packs1[0].voice_file_count, 3)
        self.assertEqual(packs1[1].voice_file_count, 2)

        # Second list_packs must NOT re-parse studio.json or audio-manifest.json
        with (
            patch.object(
                lite_service_mod.StudioWorkspace,
                "load",
                side_effect=AssertionError("expected _ws_dir_cache hit"),
            ),
            patch.object(
                lite_service_mod.StudioWorkspace,
                "audio_manifest",
                side_effect=AssertionError("expected _pack_meta_cache hit"),
            ),
        ):
            packs2 = self.service.list_packs()
        self.assertEqual([p.pack_id for p in packs2], ["pack.a", "pack.b"])

        # get_local_pack_hashes immediately reuses cached hashes without calling _load_workspaces
        with patch.object(
            self.service,
            "_load_workspaces",
            side_effect=AssertionError("expected get_local_pack_hashes to reuse cache"),
        ):
            hashes = self.service.get_local_pack_hashes()
        self.assertEqual(hashes, {"pack.a": "a" * 64, "pack.b": "b" * 64})

    def test_single_pack_invalidation_and_mtime_change(self) -> None:
        self.service.list_packs()

        # Modifying only pack.a's studio.json reloads only pack.a (pack.b stays cached!)
        time.sleep(0.01)
        studio_a = self.ws_a / "studio.json"
        data = json.loads(studio_a.read_text(encoding="utf-8"))
        data["pack"]["name"] = "Pack Alpha Renamed"
        studio_a.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        loaded_dirs: list[str] = []
        orig_load = lite_service_mod.StudioWorkspace.load

        def _spy_load(path):
            loaded_dirs.append(Path(path).name)
            return orig_load(path)

        with patch.object(lite_service_mod.StudioWorkspace, "load", side_effect=_spy_load):
            packs = self.service.list_packs()
        self.assertEqual(loaded_dirs, ["pack_a"])
        by_id = {p.pack_id: p for p in packs}
        self.assertEqual(by_id["pack.a"].name, "Pack Alpha Renamed")

        # Precise invalidate_pack_cache(pack_id) evicts only pack.a
        self.service.invalidate_pack_cache("pack.a", invalidate_voices=True)
        loaded_dirs.clear()
        with patch.object(lite_service_mod.StudioWorkspace, "load", side_effect=_spy_load):
            info_a = self.service.get_pack_info("pack.a")
        self.assertIsNotNone(info_a)
        self.assertEqual(loaded_dirs, ["pack_a"])

        # Deleting pack.b updates cached hashes and removes only pack.b
        self.service.delete_packs(["pack.b"])
        hashes_after = self.service.get_local_pack_hashes()
        self.assertEqual(hashes_after, {"pack.a": "a" * 64})


class WatermarkAndOverlayRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.avatar_path = Path(self._tmp.name) / "hero_avatar.png"
        # Non-uniform gradient test image to expose any alignment or alpha discrepancy
        img = Image.new("RGBA", (180, 180), (0, 0, 0, 0))
        px = img.load()
        for y in range(180):
            for x in range(180):
                px[x, y] = ((x * 2) % 255, (y * 2) % 255, 180, 255 if x > 10 else 128)
        img.save(self.avatar_path, format="PNG")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_vectorized_watermark_matches_reference_pixels_and_is_fast(self) -> None:
        ref = _reference_watermark_pil_nested_loop(self.avatar_path, width=92, height=64)
        opt = render_hero_slot_watermark_pil(self.avatar_path, width=92, height=64)

        self.assertEqual(opt.size, (184, 128))
        self.assertEqual(opt.mode, "RGBA")
        self.assertEqual(opt.size, ref.size)

        diff = ImageChops.difference(ref, opt)
        extrema = diff.getextrema()
        max_diff = max(hi for _lo, hi in extrema)
        self.assertEqual(max_diff, 0, f"Pixel mismatch vs reference watermark: extrema={extrema}")

        # Speed sanity check: 16 watermarks (startup burst) should finish well under 150ms
        t0 = time.perf_counter()
        for _ in range(16):
            render_hero_slot_watermark_pil(self.avatar_path, width=92, height=64)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 150.0)

    def test_selection_overlay_pil_dimensions_and_visual_state(self) -> None:
        core = render_skin_tile_core_pil(self.avatar_path, "Test Skin")
        rest = compose_framed_skin_tile(core, hover_progress=0.0, phys_scale=1.0)
        unselected = compose_selection_overlay_pil(rest, selected=False, phys_scale=1.0)
        selected = compose_selection_overlay_pil(rest, selected=True, phys_scale=1.0)

        self.assertEqual(unselected.size, rest.size)
        self.assertEqual(selected.size, rest.size)
        self.assertEqual(selected.mode, "RGBA")
        # Selected and unselected overlays must visually differ
        diff = ImageChops.difference(unselected, selected)
        self.assertGreater(max(hi for _lo, hi in diff.getextrema()), 50)


class SpinnerOptimizationTests(unittest.TestCase):
    def test_spinner_default_frame_count_and_distinct_rotations(self) -> None:
        frames = render_spinner_frames_pil(54)
        self.assertGreaterEqual(len(frames), 18)
        self.assertLessEqual(len(frames), 24)
        for im in frames:
            self.assertEqual(im.size, (54, 54))
            self.assertEqual(im.mode, "RGBA")
        # Opposite frames must differ (verifies rotation actually advances)
        diff = ImageChops.difference(frames[0], frames[len(frames) // 2])
        self.assertGreater(max(hi for _lo, hi in diff.getextrema()), 40)

    def test_loading_ring_overlay_lazy_frame_generation(self) -> None:
        overlay = object.__new__(LoadingRingOverlay)
        overlay._ring_logical_size = 54
        overlay._frames = []
        overlay._spinner_template = None
        overlay._frames_scale = -1.0
        overlay._frame_idx = 0
        overlay._anim_job = None
        overlay._visible = False
        overlay._title_label = MagicMock()
        overlay._sub_label = MagicMock()
        overlay._ring_label = MagicMock()
        overlay.place = MagicMock()
        overlay.lift = MagicMock()
        overlay.after = MagicMock(return_value="job-1")
        overlay.after_cancel = MagicMock()
        overlay.winfo_exists = MagicMock(return_value=True)

        created_photos: list[object] = []

        def _fake_photo(pil_img, master=None):
            tok = ("photo", len(created_photos), pil_img.size)
            created_photos.append(tok)
            return tok

        with (
            patch("ui.animations.ImageTk.PhotoImage", side_effect=_fake_photo),
            patch("ui.animations.ctk.ScalingTracker.get_widget_scaling", return_value=1.0),
        ):
            overlay.show("正在导入…", "测试")
            # Only frame 0 should be materialized on initial show!
            self.assertEqual(len(created_photos), 1)
            self.assertEqual(sum(1 for f in overlay._frames if f is not None), 1)
            self.assertIsNotNone(overlay._frames[0])

            # Advance two ticks -> frames 1 and 2 lazily materialized
            overlay._tick_spin()
            overlay._tick_spin()
            self.assertEqual(len(created_photos), 3)
            self.assertEqual(sum(1 for f in overlay._frames if f is not None), 3)

            # Fetching frame 0 again hits cache (no new PhotoImage created)
            again = overlay._get_frame(0)
            self.assertEqual(again, overlay._frames[0])
            self.assertEqual(len(created_photos), 3)


class DesktopCoreAppLogicTests(unittest.TestCase):
    def _make_dummy_pack(
        self,
        pack_id: str,
        name: str = "Skin A",
        *,
        assigned_adapter_ids: tuple[str, ...] = (),
        deployed: bool = False,
        voice_file_count: int = 2,
    ) -> PackInfo:
        return PackInfo(
            pack_id=pack_id,
            name=name,
            version="1.0.0",
            source_hero="Vanessa",
            source_hero_display="Vanessa-瓦内莎（海盗）",
            source_skin="Skin_VAN_01/A",
            assigned_adapter_id=assigned_adapter_ids[0] if assigned_adapter_ids else None,
            assigned_hero="Vanessa" if assigned_adapter_ids else None,
            assigned_hero_display="Vanessa-瓦内莎（海盗）" if assigned_adapter_ids else None,
            visual_slot_count=3,
            has_spine=True,
            audio_route_count=1,
            thumbnail_path=None,
            workspace_dir=Path("/tmp/fake_ws"),
            voice_file_count=voice_file_count,
            deployed=deployed,
            assigned_adapter_ids=assigned_adapter_ids,
        )

    def test_bounded_lru_cache_eviction_and_promotion(self) -> None:
        cache = lite_app._BoundedLRUCache(3)
        self.assertIsInstance(cache, OrderedDict)
        cache["k1"] = 1
        cache["k2"] = 2
        cache["k3"] = 3
        # Promote k1 via get() so k2 becomes least-recently-used
        self.assertEqual(cache.get("k1"), 1)
        cache["k4"] = 4
        self.assertEqual(len(cache), 3)
        self.assertNotIn("k2", cache)
        self.assertIn("k1", cache)
        self.assertIn("k3", cache)
        self.assertIn("k4", cache)

        # Verify default capacity constants are bounded
        self.assertEqual(lite_app._CORE_PIL_CACHE_MAX, 256)
        self.assertEqual(lite_app._TILE_FRAME_CACHE_MAX, 384)
        self.assertEqual(lite_app._SLOT_THUMB_CACHE_MAX, 128)

    def test_lazy_hover_frames_and_lightweight_select_mode(self) -> None:
        dummy = object.__new__(lite_app.BazaarSkinLiteApp)
        dummy._core_pil_cache = lite_app._BoundedLRUCache(256)
        dummy._tile_rest_pil_cache = lite_app._BoundedLRUCache(384)
        dummy._tile_frame_cache = lite_app._BoundedLRUCache(384)
        dummy._skin_tile_frames_by_id = {}
        dummy._select_mode = False
        dummy._selected_pack_ids = set()
        dummy.skin_scroll = MagicMock()
        dummy._widget_scaling = MagicMock(return_value=1.0)

        pack = self._make_dummy_pack("pack.lazy", "Lazy Skin")
        fake_photos: list[tuple] = []

        def _fake_photo(pil_img, master=None):
            tok = ("tkphoto", len(fake_photos), pil_img.size)
            fake_photos.append(tok)
            return tok

        with (
            patch("app.ImageTk.PhotoImage", side_effect=_fake_photo),
            patch(
                "app.compose_framed_skin_tile",
                wraps=compose_framed_skin_tile,
            ) as spy_compose,
            patch(
                "app.compose_selection_overlay_pil",
                wraps=compose_selection_overlay_pil,
            ) as spy_overlay,
        ):
            # 1. Initial call renders ONLY t=0 rest frame (1 frame, not 5)
            f_init = dummy._get_cached_tile_frames(pack, 1.0)
            self.assertEqual(len(f_init), 1)
            self.assertEqual(spy_compose.call_count, 1)
            self.assertEqual(spy_compose.call_args.kwargs["hover_progress"], 0.0)

            # 2. Second initial call hits cache with 0 renders
            f_init2 = dummy._get_cached_tile_frames(pack, 1.0)
            self.assertIs(f_init2, f_init)
            self.assertEqual(spy_compose.call_count, 1)

            # 3. First hover lazily renders ONLY the remaining 4 frames (reusing frame 0)
            f_hover = dummy._ensure_hover_tile_frames(pack, phys_scale=1.0)
            self.assertEqual(len(f_hover), len(lite_app._HOVER_FRAME_STEPS))
            self.assertIs(f_hover[0], f_init[0])
            self.assertEqual(spy_compose.call_count, len(lite_app._HOVER_FRAME_STEPS))

            # 4. Entering multi-select mode uses lightweight overlay (1 frame, 0 compose_framed_skin_tile calls)
            dummy._select_mode = True
            f_sel_off = dummy._get_cached_tile_frames(pack, 1.0)
            self.assertEqual(len(f_sel_off), 1)
            self.assertEqual(spy_overlay.call_count, 1)
            self.assertEqual(spy_compose.call_count, len(lite_app._HOVER_FRAME_STEPS))

            # 5. Selecting pack generates 1 selected overlay frame; base 5-frame cache stays intact
            dummy._selected_pack_ids.add(pack.pack_id)
            f_sel_on = dummy._get_cached_tile_frames(pack, 1.0)
            self.assertEqual(len(f_sel_on), 1)
            self.assertEqual(spy_overlay.call_count, 2)
            self.assertEqual(spy_compose.call_count, len(lite_app._HOVER_FRAME_STEPS))

            # 6. Exiting multi-select immediately hits the preserved 5-frame base cache!
            dummy._select_mode = False
            dummy._selected_pack_ids.clear()
            f_back = dummy._get_cached_tile_frames(pack, 1.0, include_hover=True)
            self.assertIs(f_back, f_hover)
            self.assertEqual(spy_compose.call_count, len(lite_app._HOVER_FRAME_STEPS))

    def test_reload_pack_assignments_in_place_avoids_list_packs(self) -> None:
        dummy = object.__new__(lite_app.BazaarSkinLiteApp)
        svc = LiteSkinService()
        svc._settings["enabled_packs"] = {"mak-default": "pack.1"}
        dummy.service = svc
        dummy.packs = [
            self._make_dummy_pack("pack.1", "Skin 1", assigned_adapter_ids=()),
            self._make_dummy_pack("pack.2", "Skin 2", assigned_adapter_ids=("vanessa-default",)),
        ]

        with patch.object(
            svc,
            "list_packs",
            side_effect=AssertionError("must not call list_packs on assignment update"),
        ):
            dummy._reload_pack_assignments_in_place()

        by_id = {p.pack_id: p for p in dummy.packs}
        self.assertEqual(by_id["pack.1"].assigned_adapter_ids, ("mak-default",))
        self.assertEqual(by_id["pack.1"].assigned_hero, "Mak")
        self.assertEqual(by_id["pack.2"].assigned_adapter_ids, ())
        self.assertIsNone(by_id["pack.2"].assigned_adapter_id)

    def test_open_settings_dialog_passes_none_voices_and_incremental_on_saved(self) -> None:
        dummy = object.__new__(lite_app.BazaarSkinLiteApp)
        dummy.busy = False
        pack = self._make_dummy_pack("pack.settings", "Settings Skin", assigned_adapter_ids=("mak-default",))
        updated_pack = self._make_dummy_pack("pack.settings", "Settings Skin", assigned_adapter_ids=("mak-default",), deployed=True)
        dummy.packs = [pack]
        dummy.status_label = MagicMock()
        dummy._refresh_hero_slots_for_adapters = MagicMock()
        dummy._refresh_skin_tiles_in_place = MagicMock()
        dummy._update_buttons = MagicMock()
        dummy.refresh_all = MagicMock(side_effect=AssertionError("must not call blocking refresh_all"))
        dummy.refresh_async = MagicMock()

        svc = MagicMock()
        svc.get_skin_placement.return_value = {
            "has_spine": True,
            "has_portrait": False,
            "has_standing": False,
        }
        svc.get_skin_voices.side_effect = AssertionError("must not load voices synchronously")
        svc.get_pack_info.return_value = updated_pack
        dummy.service = svc

        captured = {}

        def _fake_dialog(parent, service, p, placement, voice_data=None, *, on_saved):
            captured["args"] = (parent, service, p, placement, voice_data)
            captured["on_saved"] = on_saved
            return MagicMock()

        with patch("app.SkinSettingsDialog", side_effect=_fake_dialog):
            dummy._open_settings_dialog(pack)

        self.assertIsNone(captured["args"][4])
        svc.get_skin_voices.assert_not_called()

        # Trigger on_saved -> must do single-pack refresh, NOT blocking refresh_all()
        captured["on_saved"]()
        svc.get_pack_info.assert_called_once_with("pack.settings")
        dummy._refresh_hero_slots_for_adapters.assert_called_once_with({"mak-default"})
        dummy._refresh_skin_tiles_in_place.assert_called_once_with({"pack.settings"})
        dummy.refresh_all.assert_not_called()

    def test_stop_busy_and_delete_paths_use_refresh_async(self) -> None:
        dummy = object.__new__(lite_app.BazaarSkinLiteApp)
        dummy.busy = True
        dummy.loading_overlay = MagicMock()
        dummy.progress = MagicMock()
        dummy._set_file_drop_hover = MagicMock()
        dummy._update_buttons = MagicMock()
        dummy.refresh_all = MagicMock(side_effect=AssertionError("must not call blocking refresh_all"))
        dummy.refresh_async = MagicMock()

        dummy._stop_busy()
        self.assertFalse(dummy.busy)
        dummy.refresh_async.assert_called_once()
        dummy.refresh_all.assert_not_called()

        # _delete_pack uses in-memory removal + refresh_async
        pack = self._make_dummy_pack("pack.del", "To Delete")
        dummy.packs = [pack]
        dummy._selected_pack_ids = {"pack.del"}
        dummy.service = MagicMock()
        dummy._render_all_hero_slots = MagicMock()
        dummy._sync_skin_grid = MagicMock()
        dummy._recompute_store_update_count = MagicMock()
        dummy.status_label = MagicMock()
        dummy.refresh_async.reset_mock()

        with patch("app.messagebox.askyesno", return_value=True):
            dummy._delete_pack(pack)
        dummy.service.delete_pack.assert_called_once_with("pack.del")
        self.assertEqual(dummy.packs, [])
        dummy.refresh_async.assert_called_once()
        dummy.refresh_all.assert_not_called()


if __name__ == "__main__":
    unittest.main()
