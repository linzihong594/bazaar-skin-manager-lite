#!/usr/bin/env python3
"""Headless unit tests for P0-3, P1-2, and P1-3 dialog & preview performance optimizations."""

from __future__ import annotations

import array
import ctypes
from dataclasses import dataclass
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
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
from core.native_skins import NativeSkinEntry
from core.skin_store import StoreCatalog, StoreSkinItem
from core.spine_gl_renderer import SpineGLRenderer
from ui import native_skin_picker as picker_mod
from ui import settings_dialog as settings_mod
from ui import skin_store_dialog as store_mod


def _make_sample_rgba(size: tuple[int, int] = (512, 512), color=(180, 90, 220, 255)) -> Image.Image:
    im = Image.new("RGBA", size, color)
    return im


@dataclass
class _FakeVoice:
    file: str
    filename: str
    title: str
    subtitle: str
    abs_path: Path
    duration_sec: float = 1.5


@dataclass
class _FakePack:
    pack_id: str = "pack.perf.test"
    name: str = "性能测试皮肤"
    deployed: bool = False


def _make_fake_placement(tmp_dir: Path, *, has_spine: bool = False) -> dict:
    portrait_path = tmp_dir / "portrait.png"
    bg_path = tmp_dir / "portrait_bg.png"
    _make_sample_rgba((512, 512), (200, 110, 60, 255)).save(portrait_path)
    _make_sample_rgba((512, 512), (30, 50, 90, 255)).save(bg_path)
    return {
        "has_spine": has_spine,
        "has_portrait": True,
        "has_standing": False,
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
        "scene_placements": {},
        "scene_placements_default": {},
        "scene_auto_normalize": True,
        "portrait": {
            "offset_x": 0.0,
            "offset_y": 0.0,
            "scale": 1.0,
            "pop_out_top": True,
            "default_pop_out_top": True,
        },
        "portrait_path": str(portrait_path),
        "portrait_background_path": str(bg_path),
        "standing": {"offset_x": 0.0, "offset_y": 0.0, "scale": 1.0},
        "standing_path": None,
    }


def _pump_tk(root: ctk.CTk, duration_sec: float = 0.05) -> None:
    deadline = time.perf_counter() + duration_sec
    while time.perf_counter() < deadline:
        try:
            root.update()
        except Exception:
            break
        time.sleep(0.005)


class TestPortraitFrameCacheAndFastPreview(unittest.TestCase):
    """P1-2: Portrait mask/checkerboard/frame layer bounded cache & fast_preview."""

    def setUp(self) -> None:
        pf.clear_portrait_frame_caches()

    def test_build_portrait_frame_layers_cache_hits_and_keys(self) -> None:
        # First call -> miss
        u1, m1, o1 = pf.build_portrait_frame_layers(256, pop_out_top=True, show_frame=True)
        stats1 = pf.get_portrait_frame_cache_stats()
        self.assertEqual(stats1["frame_layers_misses"], 1)
        self.assertEqual(stats1["frame_layers_hits"], 0)
        self.assertEqual(u1.size, (256, 256))
        self.assertEqual(m1.size, (256, 256))
        self.assertIsNone(o1)

        # Second call with same key -> cache hit returning same layer objects
        u2, m2, o2 = pf.build_portrait_frame_layers(256, pop_out_top=True, show_frame=True)
        stats2 = pf.get_portrait_frame_cache_stats()
        self.assertEqual(stats2["frame_layers_hits"], 1)
        self.assertIs(u1, u2)
        self.assertIs(m1, m2)
        self.assertIsNone(o2)

        # Distinct key (pop_out_top=False, show_frame=True) -> miss, overlay present
        _u3, _m3, o3 = pf.build_portrait_frame_layers(256, pop_out_top=False, show_frame=True)
        self.assertIsNotNone(o3)
        # Distinct key (pop_out_top=False, show_frame=False) -> miss, overlay None
        _u4, _m4, o4 = pf.build_portrait_frame_layers(256, pop_out_top=False, show_frame=False)
        self.assertIsNone(o4)

        stats3 = pf.get_portrait_frame_cache_stats()
        self.assertEqual(stats3["frame_layers_misses"], 3)
        self.assertEqual(stats3["frame_layers_entries"], 3)

    def test_bounded_cache_eviction(self) -> None:
        for sz in range(64, 64 + pf._MAX_FRAME_LAYERS_CACHE + 8):
            pf.build_portrait_frame_layers(sz, pop_out_top=True, show_frame=True)
        stats = pf.get_portrait_frame_cache_stats()
        self.assertLessEqual(stats["frame_layers_entries"], pf._MAX_FRAME_LAYERS_CACHE)
        self.assertLessEqual(stats["checker_entries"], pf._MAX_CHECKER_CACHE)
        self.assertLessEqual(stats["arch_mask_entries"], pf._MAX_MASK_CACHE)

    def test_fast_preview_consistency_and_speedup(self) -> None:
        src = _make_sample_rgba((1024, 1024), (210, 120, 40, 255))
        bg = _make_sample_rgba((1024, 1024), (25, 45, 85, 255))

        # Warm caches once
        hq = pf.render_portrait_preview_with_frame(
            src,
            offset_x=24.0,
            offset_y=-18.0,
            scale=1.25,
            preview_size=360,
            pop_out_top=True,
            background_image=bg,
            fast_preview=False,
        )
        fast = pf.render_portrait_preview_with_frame(
            src,
            offset_x=24.0,
            offset_y=-18.0,
            scale=1.25,
            preview_size=360,
            pop_out_top=True,
            background_image=bg,
            fast_preview=True,
        )
        self.assertEqual(hq.size, (360, 360))
        self.assertEqual(fast.size, (360, 360))
        self.assertEqual(hq.mode, "RGBA")
        self.assertEqual(fast.mode, "RGBA")

        # Verify subsequent calls hit mask, checkerboard, and background caches
        before = pf.get_portrait_frame_cache_stats()
        t0 = time.perf_counter()
        for i in range(10):
            pf.render_portrait_preview_with_frame(
                src,
                offset_x=float(i * 4),
                offset_y=float(-i * 3),
                scale=1.1 + i * 0.02,
                preview_size=360,
                pop_out_top=True,
                background_image=bg,
                fast_preview=True,
            )
        fast_elapsed = time.perf_counter() - t0
        after = pf.get_portrait_frame_cache_stats()

        self.assertEqual(after["mask_misses"], before["mask_misses"])
        self.assertEqual(after["checker_misses"], before["checker_misses"])
        self.assertEqual(after["bg_misses"], before["bg_misses"])
        self.assertGreaterEqual(after["mask_hits"] - before["mask_hits"], 20)
        self.assertGreaterEqual(after["bg_hits"] - before["bg_hits"], 10)

        t1 = time.perf_counter()
        for i in range(10):
            pf.render_portrait_preview_with_frame(
                src,
                offset_x=float(i * 4),
                offset_y=float(-i * 3),
                scale=1.1 + i * 0.02,
                preview_size=360,
                pop_out_top=True,
                background_image=bg,
                fast_preview=False,
            )
        hq_elapsed = time.perf_counter() - t1
        self.assertLess(fast_elapsed, hq_elapsed * 1.15)

        # Standing preview fast_preview compatibility check
        standing_fast = pf.render_standing_preview(
            src, offset_x=10.0, offset_y=-5.0, scale=1.1, preview_size=(300, 380), fast_preview=True
        )
        self.assertEqual(standing_fast.size, (300, 380))
        self.assertEqual(standing_fast.mode, "RGBA")


class TestSpineGLRendererBuffers(unittest.TestCase):
    """P1-2: SpineGLRenderer reusable vertex/UV/index buffers & glReadPixels copy safety."""

    def _make_bare_renderer(self) -> SpineGLRenderer:
        r = SpineGLRenderer.__new__(SpineGLRenderer)
        r._closed = True
        r._vertex_buf = array.array("f")
        r._uv_buf = array.array("f")
        r._index_buf = array.array("I")
        r._read_buf = None
        return r

    def test_reusable_float_and_uint_buffers_grow_without_reallocation(self) -> None:
        r = self._make_bare_renderer()
        addr1 = r._fill_float_buffer(r._vertex_buf, [1.5, -2.25, 3.0, 4.5, 5.0, 6.0, 7.5, 8.0])
        cap1 = len(r._vertex_buf)
        self.assertGreaterEqual(cap1, 256)
        self.assertAlmostEqual(r._vertex_buf[0], 1.5, places=5)
        self.assertAlmostEqual(r._vertex_buf[1], -2.25, places=5)

        # Subsequent slot within capacity reuses the exact same backing memory address
        addr2 = r._fill_float_buffer(r._vertex_buf, [9.0, 10.0, 11.0, 12.0])
        self.assertEqual(addr1, addr2)
        self.assertEqual(len(r._vertex_buf), cap1)
        self.assertAlmostEqual(r._vertex_buf[0], 9.0, places=5)
        self.assertAlmostEqual(r._vertex_buf[3], 12.0, places=5)

        # Exceeding capacity grows geometrically
        big_verts = [float(i) for i in range(600)]
        r._fill_float_buffer(r._vertex_buf, big_verts)
        self.assertGreaterEqual(len(r._vertex_buf), 600)
        self.assertAlmostEqual(r._vertex_buf[599], 599.0, places=5)

        # Existing array.array('f') is passed through zero-copy
        prepacked = array.array("f", [0.1, 0.2, 0.3, 0.4])
        self.assertEqual(r._fill_float_buffer(r._uv_buf, prepacked), prepacked.buffer_info()[0])

        # Uint index buffer reuse
        i_addr1 = r._fill_uint_buffer(r._index_buf, [0, 1, 2, 2, 3, 0])
        i_addr2 = r._fill_uint_buffer(r._index_buf, [0, 2, 3])
        self.assertEqual(i_addr1, i_addr2)
        self.assertEqual(list(r._index_buf[:3]), [0, 2, 3])

    def test_read_buf_to_image_flip_and_copy_safety(self) -> None:
        r = self._make_bare_renderer()
        w, h = 4, 2
        r._read_buf = (ctypes.c_ubyte * (w * h * 4))()
        # OpenGL row 0 (bottom) = red; OpenGL row 1 (top) = blue
        for x in range(w):
            b0 = x * 4
            r._read_buf[b0 : b0 + 4] = [255, 0, 0, 255]
            b1 = (w + x) * 4
            r._read_buf[b1 : b1 + 4] = [0, 0, 255, 255]

        safe_img = r._read_buf_to_image(w, h, copy=True)
        view_img = r._read_buf_to_image(w, h, copy=False)
        self.assertEqual(safe_img.getpixel((0, 0)), (0, 0, 255, 255))
        self.assertEqual(safe_img.getpixel((0, 1)), (255, 0, 0, 255))
        self.assertEqual(view_img.getpixel((0, 0)), (0, 0, 255, 255))

        # Overwrite _read_buf as next frame would: safe_img must remain intact!
        for x in range(w):
            b1 = (w + x) * 4
            r._read_buf[b1 : b1 + 4] = [0, 255, 0, 255]
        self.assertEqual(safe_img.getpixel((0, 0)), (0, 0, 255, 255))
        self.assertEqual(view_img.getpixel((0, 0)), (0, 255, 0, 255))


class TestDialogsPerfWithTk(unittest.TestCase):
    """P0-3, P1-2, P1-3: SettingsDialog, SkinStoreDialog, NativeSkinPickerDialog optimizations."""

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

    def test_settings_dialog_async_voices_pool_debounce_overlay_and_photo_reuse(self) -> None:
        voices = [
            _FakeVoice(
                file=f"voice_{i}.wav",
                filename=f"voice_{i}.wav",
                title=f"台词语音 {i}" if i % 2 == 0 else f"战斗台词 {i}",
                subtitle=f"subtitle_{i}",
                abs_path=self.tmp_dir / f"voice_{i}.wav",
            )
            for i in range(8)
        ]
        voice_payload = {
            "voices": voices,
            "slots": [
                {
                    "logical_slot": "PvP_Intro.Right",
                    "display_name": "开战亮相",
                    "group": "战斗",
                    "description": "开战触发",
                    "assigned_files": ["voice_0.wav"],
                    "default_files": ["voice_0.wav"],
                },
                {
                    "logical_slot": "Victory",
                    "display_name": "胜利欢呼",
                    "group": "结算",
                    "description": "胜利触发",
                    "assigned_files": ["voice_1.wav"],
                    "default_files": ["voice_1.wav"],
                },
            ],
        }

        gate = threading.Event()
        svc = MagicMock()

        def _slow_get_voices(_pack_id: str) -> dict:
            gate.wait(timeout=2.0)
            return voice_payload

        svc.get_skin_voices.side_effect = _slow_get_voices
        placement = _make_fake_placement(self.tmp_dir, has_spine=False)

        t0 = time.perf_counter()
        dlg = settings_mod.SkinSettingsDialog(
            self.root,
            svc,
            _FakePack(),
            placement,
            voices=None,
            on_saved=lambda: None,
        )
        open_elapsed = time.perf_counter() - t0
        dlg.withdraw()
        try:
            # 1. Instant open with voices=None while service.get_skin_voices is still blocked
            self.assertLess(open_elapsed, 1.5)
            self.assertTrue(dlg._voices_loading)
            self.assertEqual(dlg._voice_status_lbl.cget("text"), "正在加载语音列表...")

            # Release background voice loader and pump Tk event loop
            gate.set()
            deadline = time.perf_counter() + 2.0
            while dlg._voices_loading and time.perf_counter() < deadline:
                _pump_tk(self.root, 0.02)

            self.assertFalse(dlg._voices_loading)
            self.assertTrue(dlg.has_voices)
            self.assertEqual(len(dlg._voice_row_pool), 8)
            # Async voice population must NOT falsely mark dialog dirty
            self.assertFalse(dlg.has_unsaved_changes())

            # 2. Voice row pool reuse & 150ms search debounce
            original_rows = {k: v["row"] for k, v in dlg._voice_row_pool.items()}
            render_calls = 0
            orig_render = dlg._render_voice_list

            def _counting_render(*args, **kwargs):
                nonlocal render_calls
                render_calls += 1
                return orig_render(*args, **kwargs)

            with patch.object(dlg, "_render_voice_list", side_effect=_counting_render):
                dlg._search_var.set("战")
                dlg._search_var.set("战斗")
                dlg._search_var.set("战斗台")
                # Before debounce fires, 0 renders should have occurred
                self.assertEqual(render_calls, 0)
                self.assertIsNotNone(dlg._voice_search_job)
                # Pump past 150ms debounce
                _pump_tk(self.root, 0.22)
                self.assertEqual(render_calls, 1)

            # Exact same CTkFrame instances reused (zero destroy/recreate)
            self.assertEqual({k: v["row"] for k, v in dlg._voice_row_pool.items()}, original_rows)
            visible_rows = [k for k, v in dlg._voice_row_pool.items() if v["grid_row"] is not None]
            self.assertEqual(len(visible_rows), 4)

            # 3. Single PhotoImage reuse on canvas
            frame_a = Image.new("RGBA", (320, 240), (10, 20, 30, 255))
            frame_b = Image.new("RGBA", (320, 240), (40, 50, 60, 255))
            frame_c = Image.new("RGBA", (400, 300), (70, 80, 90, 255))
            dlg._present_frame_to_canvas(frame_a)
            photo_first = dlg._canvas_photo
            item_first = dlg._canvas_image_id
            dlg._present_frame_to_canvas(frame_b)
            # Same size -> exact same PhotoImage & canvas item reused via paste()
            self.assertIs(dlg._canvas_photo, photo_first)
            self.assertEqual(dlg._canvas_image_id, item_first)
            # Resize -> new PhotoImage but still reuses persistent canvas item
            dlg._present_frame_to_canvas(frame_c)
            self.assertIsNot(dlg._canvas_photo, photo_first)
            self.assertEqual(dlg._canvas_image_id, item_first)

            # 4. Static 5-scene overlay cache hits
            for scene_key in (
                dlg.SCENE_BASE_KEY,
                "MainMenu",
                "PvpScreen",
                "EndOfDayScreen",
                "EndOfGameScreen",
                "CollectionsScreen",
            ):
                ov1 = dlg._get_scene_reference_overlay(scene_key, 640, 360)
                ov2 = dlg._get_scene_reference_overlay(scene_key, 640, 360)
                self.assertIsNotNone(ov1)
                self.assertEqual(ov1.size, (640, 360))
                self.assertIs(ov1, ov2)
            # __base__ and MainMenu share the same normalized cache entry -> 5 entries total
            self.assertEqual(len(dlg._scene_overlay_cache), 5)

            # 5. Static portrait drag/slider fast_preview -> release/debounce HQ refine
            dlg._switch_tab(dlg.TAB_PORTRAIT)
            dlg._on_slider_x(30.0)
            self.assertTrue(dlg._use_fast_preview)
            self.assertIsNotNone(dlg._hq_refine_job)
            dlg._on_slider_release()
            self.assertFalse(dlg._use_fast_preview)
            self.assertIsNone(dlg._hq_refine_job)

            # Drag move -> fast_preview=True, debounce refines to False after 120ms
            dlg._on_slider_scale(1.15)
            self.assertTrue(dlg._use_fast_preview)
            _pump_tk(self.root, 0.18)
            self.assertFalse(dlg._use_fast_preview)
        finally:
            dlg.destroy()

    def test_skin_store_search_debounce_card_pool_and_concurrent_thumb_pool(self) -> None:
        items = tuple(
            StoreSkinItem(
                pack_id=f"pack.store.{i}",
                slug=f"slug-{i}",
                name=f"皮肤 {i}",
                display_name=f"干员{i} · 皮肤{i}",
                operator=f"干员{i}",
                skin_subtitle=f"主题{i}",
                series="测试系列",
                version="1.0.0",
                asset_name=f"skin_{i}.zip",
                download_url=f"https://example.com/skin_{i}.zip",
                sha256=f"{i:064x}",
                size=10 * 1024 * 1024,
                thumb_url=f"https://example.com/thumb_{i}.jpg",
                thumb_fallback_url="",
                thumb_sha256=f"{i:064x}",
            )
            for i in range(12)
        )
        catalog = StoreCatalog(
            catalog_name="性能测试皮肤库",
            repo="test/repo",
            release_tag="v1",
            updated_at_utc="2026-12-28T00:00:00Z",
            items=items,
        )

        # Create real dummy JPEG thumbnails on disk for background decode test
        thumb_files: dict[str, Path] = {}
        for idx, it in enumerate(items):
            p = self.tmp_dir / f"{it.slug}.jpg"
            Image.new("RGB", (180, 180), ((idx * 20) % 255, 90, 160)).save(p, format="JPEG")
            thumb_files[it.pack_id] = p

        svc = MagicMock()
        svc.get_local_pack_hashes.return_value = {}
        svc.store_use_mirror = True
        svc.store_catalog_url = ""

        with patch.object(store_mod.SkinStoreDialog, "_refresh_catalog_async", lambda self: None):
            dlg = store_mod.SkinStoreDialog(self.root, svc)
            dlg.withdraw()
            try:
                # 1. Verify concurrent ThreadPoolExecutor (max_workers=4) + background PIL decode
                active_workers = 0
                max_concurrent = 0
                lock = threading.Lock()

                def _fake_download(item: StoreSkinItem, **_kwargs) -> Path:
                    nonlocal active_workers, max_concurrent
                    with lock:
                        active_workers += 1
                        if active_workers > max_concurrent:
                            max_concurrent = active_workers
                    time.sleep(0.03)
                    with lock:
                        active_workers -= 1
                    return thumb_files[item.pack_id]

                with patch.object(store_mod, "download_thumbnail", side_effect=_fake_download):
                    dlg._on_catalog_loaded(catalog)
                    # Wait for background pool to decode all 12 thumbnails
                    deadline = time.perf_counter() + 3.0
                    while dlg._thumb_queue.qsize() < 12 and time.perf_counter() < deadline:
                        time.sleep(0.01)

                self.assertEqual(dlg._thumb_queue.qsize(), 12)
                self.assertGreaterEqual(max_concurrent, 2)
                self.assertLessEqual(max_concurrent, store_mod.SkinStoreDialog._THUMB_MAX_WORKERS)

                # 2. Verify main-thread tick rate limiting (max 6 thumbs per tick)
                mounted1 = dlg._drain_thumb_queue(max_items=6)
                self.assertEqual(mounted1, 6)
                self.assertEqual(dlg._thumb_queue.qsize(), 6)
                mounted2 = dlg._drain_thumb_queue(max_items=6)
                self.assertEqual(mounted2, 6)
                self.assertEqual(dlg._thumb_queue.qsize(), 0)
                self.assertEqual(len(dlg._thumb_ctk_refs), 12)

                # 3. Verify card widget pool reuse + 150ms search debounce
                original_cards = {pid: ui["card"] for pid, ui in dlg._cards_by_id.items()}
                render_count = 0
                orig_render = dlg._render_cards

                def _counting_cards():
                    nonlocal render_count
                    render_count += 1
                    return orig_render()

                with patch.object(dlg, "_render_cards", side_effect=_counting_cards):
                    dlg.search_var.set("干")
                    dlg.search_var.set("干员1")
                    self.assertEqual(render_count, 0)
                    self.assertIsNotNone(dlg._search_job)
                    _pump_tk(self.root, 0.22)
                    self.assertEqual(render_count, 1)

                # Matching items: 干员1, 干员10, 干员11 -> 3 visible, all 12 cards kept in pool
                self.assertEqual(len(dlg._visible_card_ids), 3)
                self.assertEqual({pid: ui["card"] for pid, ui in dlg._cards_by_id.items()}, original_cards)
                for pid, ui in dlg._cards_by_id.items():
                    if pid in dlg._visible_card_ids:
                        self.assertIsNotNone(ui["grid_pos"])
                    else:
                        self.assertIsNone(ui["grid_pos"])
            finally:
                dlg.destroy()
                self.assertIsNone(dlg._thumb_executor)
                self.assertTrue(dlg._closed)

    def test_native_skin_picker_row_pool_debounce_and_predecoded_thumbs(self) -> None:
        thumb_path = self.tmp_dir / "van_thumb.png"
        _make_sample_rgba((128, 128), (60, 140, 200, 255)).save(thumb_path)

        entries = [
            NativeSkinEntry(
                adapter_id=f"vanessa-skin_van_{i:02d}",
                base_adapter_id="vanessa-default",
                hero="Vanessa",
                hero_code="VAN",
                internal_name=f"Skin_VAN_{i:02d}",
                skin_key=f"Skin_VAN_{i:02d}/A",
                skin_name_contains=f"VAN_{i:02d}",
                bundle_name=f"skin_van_{i:02d}.bundle",
                display_name_zh=f"海盗皮肤{i}" if i % 2 == 0 else f"舰长皮肤{i}",
                display_name_en=f"Pirate {i}",
                owned=(i % 2 == 0),
                thumbnail_path=thumb_path,
            )
            for i in range(6)
        ]

        svc = MagicMock()
        with patch.object(
            picker_mod.NativeSkinPickerDialog, "_start_thumb_worker", lambda self, extract_thumbs=True: None
        ):
            dlg = picker_mod.NativeSkinPickerDialog(
                self.root,
                svc,
                hero="Vanessa",
                hero_display="Vanessa",
                multi_add=True,
            )
            dlg.withdraw()
            try:
                self.assertEqual(dlg._SEARCH_DEBOUNCE_MS, 150)
                predecoded = {
                    picker_mod._thumb_cache_key(e): picker_mod._make_rounded_thumb_pil(
                        e.thumbnail_path, e.label
                    )
                    for e in entries
                }
                with patch.object(
                    picker_mod, "_make_rounded_thumb_pil", side_effect=AssertionError("UI thread decoded thumb!")
                ):
                    dlg._apply_loaded_entries(
                        entries,
                        True,
                        {"runtime_ready": True, "snapshot_mtime_ns": 1},
                        predecoded_thumbs=predecoded,
                    )

                original_rows = {k: v["row"] for k, v in dlg._row_pool.items()}
                self.assertEqual(len(original_rows), 6)

                # Filter by owned_only -> exact same row frames reused
                dlg.owned_only_var.set(True)
                dlg._render_rows()
                self.assertEqual(len(dlg._filtered_entries), 3)
                self.assertEqual({k: v["row"] for k, v in dlg._row_pool.items()}, original_rows)

                # Debounced search
                render_calls = 0
                orig_render = dlg._render_rows

                def _counting_rows():
                    nonlocal render_calls
                    render_calls += 1
                    return orig_render()

                with patch.object(dlg, "_render_rows", side_effect=_counting_rows):
                    dlg.search_var.set("海")
                    dlg.search_var.set("海盗")
                    self.assertEqual(render_calls, 0)
                    _pump_tk(self.root, 0.22)
                    self.assertEqual(render_calls, 1)

                self.assertEqual({k: v["row"] for k, v in dlg._row_pool.items()}, original_rows)
            finally:
                dlg._on_close()


if __name__ == "__main__":
    unittest.main()
