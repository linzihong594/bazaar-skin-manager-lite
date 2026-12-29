"""P2 regression checks without a display, native windows, or game assets."""
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from core.spine_runtime import SpineSkeletonRuntime
from ui import animations


class PackagingTests(unittest.TestCase):
    def test_modes_and_layout_imports(self):
        script = (Path(__file__).resolve().parents[1] / "build_exe.ps1").read_text("utf-8-sig")
        self.assertIn('[ValidateSet("onefile", "onedir")]', script)
        self.assertIn('$PackageMode = "onefile"', script)
        self.assertIn("--onedir", script)
        self.assertIn("--onefile", script)
        self.assertIn("    $modeFlag `", script)
        self.assertIn('Join-Path $distDir $exeBaseName', script)
        self.assertIn('Join-Path $outputDir "$exeBaseName.exe"', script)
        for name in ("scene_layout_model", "core.scene_layout_model"):
            self.assertIn("--hidden-import " + name + " ", script)


class ScrollTests(unittest.TestCase):
    def setUp(self):
        self.root = Mock()
        self.canvas = c = Mock()
        c.winfo_rootx.return_value = c.winfo_rooty.return_value = 0
        c.winfo_width.return_value = c.winfo_height.return_value = 400
        c.yview.return_value = (0.25, 0.45)
        c.cget.return_value = "0 -100 400 1900"
        c.bbox.return_value = (0, 0, 400, 1000)
        self.event = SimpleNamespace(x_root=40, y_root=50, delta=-120)
        self.frame = SimpleNamespace(_parent_canvas=c)
        self.enterContext(patch.object(animations, "install_foreground_scroll_guard"))
        self.enterContext(patch.object(animations, "os", SimpleNamespace(name="posix")))
        self.clock = self.enterContext(patch.object(animations.time, "monotonic", return_value=1.0))

    def controller(self, **options):
        ctrl = animations.SmoothScrollController(self.root, **options)
        ctrl.register(self.frame)
        return ctrl

    def test_region_direct_and_pixel_dedup(self):
        ctrl = self.controller(direct=True)
        ctrl._on_mouse_wheel(self.event)
        self.canvas.yview_moveto.assert_called_once_with(0.268)
        self.canvas.cget.return_value = (0, 0, 400, 2000)
        self.event.delta = -1.25
        ctrl._on_mouse_wheel(self.event)
        self.assertEqual(self.canvas.yview_moveto.call_count, 1)
        self.canvas.bbox.assert_not_called()
        self.root.after.assert_not_called()

    def test_fallback_ttl_and_recovery(self):
        ctrl = self.controller(direct=True)
        for value in ("", "0 1 400 1", "0 0 400 nan", "invalid"):
            self.canvas.cget.return_value = value
            ctrl._on_mouse_wheel(self.event)
        self.canvas.bbox.assert_called_once_with("all")
        self.clock.return_value += 0.251
        ctrl._on_mouse_wheel(self.event)
        self.assertEqual(self.canvas.bbox.call_count, 2)
        self.canvas.cget.return_value = "0 0 400 2000"
        ctrl._on_mouse_wheel(self.event)
        self.canvas.yview_moveto.assert_called_with(0.268)

    def test_damping_and_disabled(self):
        self.controller(enabled=False)
        self.root.bind_all.assert_not_called()
        ctrl = self.controller()
        ctrl._on_mouse_wheel(self.event)
        self.root.after.assert_called_once_with(32, ctrl._tick)
        ctrl._tick()
        self.assertAlmostEqual(ctrl._velocity[id(self.canvas)], 0.018 * 0.62)
        for _ in range(4):
            ctrl._tick()
        self.assertFalse(ctrl._velocity)
        self.assertIsNone(ctrl._tick_job)

    def test_stationary_pointer_rechecks_occlusion_within_ttl(self):
        animations.os.name = "nt"
        ctrl = self.controller(direct=True)
        with (patch.object(animations, "_widget_top_level_hwnd", return_value=11),
              patch.object(animations, "_top_level_hwnd_at_point", return_value=11) as hit,
              patch.object(animations, "_hwnd_belongs_to_current_process", return_value=False) as own):
            for _ in range(2):
                self.assertEqual(ctrl._on_mouse_wheel(self.event), "break")
            self.assertEqual(self.canvas.winfo_rootx.call_count, 1)
            self.clock.return_value += 0.026
            ctrl._on_mouse_wheel(self.event)
            self.assertEqual(self.canvas.winfo_rootx.call_count, 2)
            hit.return_value = 99
            self.assertEqual(ctrl._on_mouse_wheel(self.event), "break")
            own.assert_called_with(99)
            hit.return_value = 22
            own.return_value = True
            self.assertIsNone(ctrl._on_mouse_wheel(self.event))
            self.assertEqual(self.canvas.yview_moveto.call_count, 3)
            hit.return_value = 11
            ctrl._on_mouse_wheel(self.event)
            self.assertEqual(self.canvas.yview_moveto.call_count, 4)


class SpineTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        atlas = folder / "test.atlas"
        atlas.write_text("page.png\nsize: 64,64\nface\n  bounds: 0,0,32,32\n", encoding="utf8")
        self.weighted = [2, 0, 1, 2, .3, 1, 2, -3, .7,
                         1, 1, -4, 5, 1, 1, 0, 3, 4, 1]
        self.plain = [0, 1, 2, 3, 4, 5]
        mesh = dict(type="mesh", uvs=[0, 0, 1, 0, 1, 1], triangles=[0, 1, 2])
        payload = {
            "bones": [dict(name="root", x=2, rotation=21),
                      dict(name="child", parent="root", y=7, scaleX=1.2)],
            "slots": [dict(name="a", bone="root", attachment="face"),
                      dict(name="b", bone="child", attachment="face")],
            "skins": {"default": {"a": {"face": dict(mesh, vertices=self.weighted)},
                                  "b": {"face": dict(mesh, vertices=self.plain)}}},
            "ik": [dict(name="ik", target="root", mix=0)],
            "transform": [dict(name="tr", target="child")],
            "path": [dict(name="p", target="a")],
            "animations": {"move": {
                "bones": {"child": {"translate": [{}, dict(time=1, x=10, y=-4)]}},
                "deform": {"default": {"a": {"face": [{"vertices": [2, -1, 3, 4]}]}}},
            }},
        }
        path = folder / "test.json"
        path.write_text(json.dumps(payload), encoding="utf8")
        self.runtime = SpineSkeletonRuntime(path, atlas)

    def reference(self, animated):
        # Original index-based skinning, independent of the compiled influence data.
        data = iter(self.weighted)
        offsets = iter([2, -1, 3, 4] if animated else [])
        result = []
        for count in data:
            x = y = 0.0
            for _ in range(count):
                bone = self.runtime.bones[next(data)]
                u = next(data) + next(offsets, 0)
                v = next(data) + next(offsets, 0)
                weight = next(data)
                x += (u * bone.a + v * bone.b + bone.wx) * weight
                y += (u * bone.c + v * bone.d + bone.wy) * weight
            result.extend((x, y))
        return result

    def test_buffers_constraints_and_retained_frames(self):
        rt = self.runtime
        states = (rt._ik_state, rt._tr_state, rt._path_state)
        records = [group[0] for group in states]
        setup = [record.copy() for record in records]
        first = rt.evaluate_frame()
        saved = [item.vertices.copy() for item in first.draw_items]
        for index in range(20):
            for record in records:
                record.update(dict.fromkeys(record, 0.45))
            animated = index % 2 == 0
            frame = rt.evaluate_frame("move" if animated else None, index / 20)
            a, b = frame.draw_items
            self.assertIsNot(a.vertices, b.vertices)
            self.assertEqual(len(a.vertices), 6)
            self.assertLess(max(abs(x-y) for x, y in zip(a.vertices, self.reference(animated))), 1e-6)
            child = rt.bones[1]
            expected = []
            for u, v in zip(self.plain[::2], self.plain[1::2]):
                expected.extend((u*child.a + v*child.b + child.wx, u*child.c + v*child.d + child.wy))
            self.assertEqual(b.vertices, expected)
            self.assertEqual([item.vertices for item in first.draw_items], saved)
            self.assertEqual(records, setup)
            for i, group in enumerate((rt._ik_state, rt._tr_state, rt._path_state)):
                self.assertIs(group, states[i])
                self.assertIs(group[0], records[i])
            del frame, a, b
        self.assertNotEqual(saved[0], rt.evaluate_frame("move", .5).draw_items[0].vertices)
        self.assertIs(rt._att_cache["a", "face"]["weights"][0][0][0], rt.bones[0])

    def test_sparse_deform_interpolation_resets_missing_values(self):
        rt = self.runtime
        frames = [dict(vertices=[2, -4]), dict(offset=2, vertices=[8, 6])]
        def sample(t):
            return rt._eval_deform_track(frames, [0, 1], t, ("a", "face"))

        out = sample(0.25)
        self.assertEqual(out, [1.5, -3, 2, 1.5, 0, 0, 0, 0])
        self.assertIs(out, sample(1))
        self.assertEqual(out, [0, 0, 8, 6, 0, 0, 0, 0])
        frames[0]["curve"] = "stepped"
        self.assertEqual(sample(0.75), [2, -4, 0, 0, 0, 0, 0, 0])

    def test_reuse_and_timing(self):
        rt = self.runtime
        buffer_id = id(rt._att_cache["a", "face"]["buffers"][0])
        self.assertEqual(id(rt.evaluate_frame().draw_items[0].vertices), buffer_id)
        start = time.perf_counter()
        for i in range(1000):
            rt.evaluate_frame("move", i / 60)
        print(f"Spine P2: 1000 frames in {(time.perf_counter()-start)*1000:.2f} ms")
        self.assertEqual(id(rt.evaluate_frame().draw_items[0].vertices), buffer_id)
