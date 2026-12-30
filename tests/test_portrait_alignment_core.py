#!/usr/bin/env python3
"""Headless unit tests for R1/R3/R5/R7/R8/R9/R10 portrait alignment core & service layer."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

LITE_ROOT = Path(__file__).resolve().parents[1]
if str(LITE_ROOT) not in sys.path:
    sys.path.insert(0, str(LITE_ROOT))
if str(LITE_ROOT / "core") not in sys.path:
    sys.path.insert(0, str(LITE_ROOT / "core"))

from PIL import Image

import core.scene_layout_model as slm
import spine_manager_core as smc
import spine_static_preview as ssp
from core.lite_service import LiteSkinService
from core.mod_studio_core import StudioWorkspace


class _FakeUnityObj:
    def __init__(self, path_id: int, type_name: str, *, name: str = "", typetree: dict | None = None):
        self.path_id = path_id
        self.type = SimpleNamespace(name=type_name)
        self._name = name
        self._typetree = dict(typetree or {})

    def read(self):
        return SimpleNamespace(m_Name=self._name)

    def read_typetree(self):
        return dict(self._typetree)


def _build_fake_bundle_env(
    prefix: str,
    *,
    mm_scale_y: float = 0.222,
    pvp_pos: tuple[float, float, float] = (0.5, -0.25, 0.0),
    pvp_scale_y: float = 0.30,
    pvp_child_scale_y: float = 0.5,
    pvp_parent_sign_x: float = -1.0,
    eod_scale_y: float = 0.35,
    eog_scale_y: float = 0.33,
    col_scale_y: float = 0.28,
):
    """Build a minimal fake UnityPy environment with all 5 scene hierarchies."""
    objs: list[_FakeUnityObj] = []
    next_id = 100

    def alloc_id() -> int:
        nonlocal next_id
        next_id += 1
        return next_id

    # SkeletonData + TextAssets so _resolve_prefix_in_environment & _named succeed
    skel_data_pid = alloc_id()
    objs.append(_FakeUnityObj(alloc_id(), "TextAsset", name=f"{prefix}.skel"))
    objs.append(_FakeUnityObj(alloc_id(), "TextAsset", name=f"{prefix}.atlas"))
    objs.append(_FakeUnityObj(skel_data_pid, "MonoBehaviour", name=f"{prefix}_SkeletonData"))

    def add_go_and_tr(
        name: str,
        parent_tr: int,
        *,
        local_pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
        local_scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
        extra_comps: list[int] | None = None,
    ) -> tuple[int, int]:
        go_pid = alloc_id()
        tr_pid = alloc_id()
        comps = [{"component": {"m_PathID": tr_pid}}]
        for cpid in extra_comps or ():
            comps.append({"component": {"m_PathID": cpid}})
        objs.append(
            _FakeUnityObj(
                go_pid,
                "GameObject",
                name=name,
                typetree={"m_Name": name, "m_Component": comps},
            )
        )
        objs.append(
            _FakeUnityObj(
                tr_pid,
                "Transform",
                typetree={
                    "m_GameObject": {"m_PathID": go_pid},
                    "m_Father": {"m_PathID": parent_tr},
                    "m_Children": [],
                    "m_LocalPosition": {
                        "x": local_pos[0],
                        "y": local_pos[1],
                        "z": local_pos[2],
                    },
                    "m_LocalScale": {
                        "x": local_scale[0],
                        "y": local_scale[1],
                        "z": local_scale[2],
                    },
                },
            )
        )
        return go_pid, tr_pid

    def add_skel_comp() -> int:
        cpid = alloc_id()
        objs.append(
            _FakeUnityObj(
                cpid,
                "MonoBehaviour",
                typetree={"skeletonDataAsset": {"m_PathID": skel_data_pid}},
            )
        )
        return cpid

    _, root_tr = add_go_and_tr(f"{prefix}_SE_P", 0)

    # MainMenu (optional if mm_scale_y <= 0)
    if mm_scale_y > 0.0:
        _, mm_tr = add_go_and_tr("MainMenu", root_tr)
        add_go_and_tr(
            "HeroSkeleton",
            mm_tr,
            local_pos=(0.1, 0.2, 0.0),
            local_scale=(mm_scale_y, mm_scale_y, 1.0),
            extra_comps=[add_skel_comp()],
        )

    # PvpScreen with parent negative X scale + intermediate child scale
    _, pvp_tr = add_go_and_tr(
        "PvpScreen",
        root_tr,
        local_scale=(pvp_parent_sign_x, 1.0, 1.0),
    )
    _, pvp_anchor_tr = add_go_and_tr(
        "PvpAnchor",
        pvp_tr,
        local_pos=pvp_pos,
        local_scale=(pvp_scale_y, pvp_scale_y, 1.0),
    )
    add_go_and_tr(
        "PvpSkelChild",
        pvp_anchor_tr,
        local_scale=(pvp_child_scale_y, pvp_child_scale_y, 1.0),
        extra_comps=[add_skel_comp()],
    )

    # EndOfDayScreen
    _, eod_tr = add_go_and_tr("EndOfDayScreen", root_tr)
    add_go_and_tr(
        "EodAnchor",
        eod_tr,
        local_pos=(-0.4, 0.15, 0.0),
        local_scale=(eod_scale_y, eod_scale_y, 1.0),
        extra_comps=[add_skel_comp()],
    )

    # EndOfGameScreen
    _, eog_tr = add_go_and_tr("EndOfGameScreen", root_tr)
    add_go_and_tr(
        "EogAnchor",
        eog_tr,
        local_pos=(0.25, -0.1, 0.0),
        local_scale=(eog_scale_y, eog_scale_y, 1.0),
        extra_comps=[add_skel_comp()],
    )

    # CollectionsScreen
    _, col_tr = add_go_and_tr("CollectionsScreen", root_tr)
    add_go_and_tr(
        "ColAnchor",
        col_tr,
        local_pos=(-0.2, 0.3, 0.0),
        local_scale=(col_scale_y, col_scale_y, 1.0),
        extra_comps=[add_skel_comp()],
    )

    return SimpleNamespace(objects=objs)


class TestSceneLayoutModel(unittest.TestCase):
    def test_exports_and_aspect_parsing(self) -> None:
        self.assertEqual(slm.REFERENCE_WIDTH, 3840.0)
        self.assertEqual(slm.REFERENCE_HEIGHT, 2160.0)
        self.assertEqual(slm.SUPPORTED_ASPECTS, ("16:9", "16:10", "21:9"))
        self.assertEqual(slm.SUPPORTED_UI_SCALES, (1.0, 0.9, 0.85, 0.75))
        self.assertAlmostEqual(slm.aspect_ratio_value("16:9"), 16.0 / 9.0, places=6)
        self.assertAlmostEqual(slm.aspect_ratio_value("16:10"), 1.6, places=6)
        self.assertAlmostEqual(slm.aspect_ratio_value("21:9"), 21.0 / 9.0, places=6)
        self.assertAlmostEqual(slm.aspect_ratio_value("invalid"), 16.0 / 9.0, places=6)

    def test_five_scenes_16_9_ui1_exact_px_per_ui_unit_and_anchors(self) -> None:
        expected = {
            "MainMenu": (1901.0, 350.0, 2.160),
            "PvpScreen": (916.0, 160.0, 2.010),
            "EndOfDayScreen": (1245.0, 95.0, 2.015),
            "EndOfGameScreen": (512.0, 104.0, 2.032),
            "CollectionsScreen": (1462.0, 238.0, 2.000),
        }
        for scene, (exp_x, exp_y, exp_ppu) in expected.items():
            proj = slm.compute_scene_projection(scene, aspect="16:9", ui_scale=1.0)
            self.assertEqual(proj["ref_w"], 3840.0)
            self.assertEqual(proj["ref_h"], 2160.0)
            self.assertAlmostEqual(proj["anchor_x"], exp_x, places=2, msg=scene)
            self.assertAlmostEqual(proj["anchor_y_bottom"], exp_y, places=2, msg=scene)
            self.assertAlmostEqual(proj["px_per_ui_unit"], exp_ppu, places=3, msg=scene)
            self.assertAlmostEqual(proj["scale_factor"], 1.0, places=6, msg=scene)
            self.assertAlmostEqual(proj["mm_compensation_ratio"], 1.0, places=6, msg=scene)
            self.assertAlmostEqual(proj["viewport_aspect"], 16.0 / 9.0, places=6, msg=scene)
            self.assertTrue(proj["guides"], msg=f"{scene} should emit UI guides")

    def test_aspect_ratios_and_ui_scales_projection_physics(self) -> None:
        # 16:10 -> ref_w=3456, 21:9 -> ref_w=5040
        pvp_16_9 = slm.compute_scene_projection("PvpScreen", aspect="16:9", ui_scale=1.0)
        pvp_16_10 = slm.compute_scene_projection("PvpScreen", aspect="16:10", ui_scale=1.0)
        pvp_21_9 = slm.compute_scene_projection("PvpScreen", aspect="21:9", ui_scale=1.0)
        pvp_ui85 = slm.compute_scene_projection("PvpScreen", aspect="16:9", ui_scale=0.85)

        self.assertAlmostEqual(pvp_16_10["ref_w"], 3456.0, places=2)
        self.assertAlmostEqual(pvp_21_9["ref_w"], 5040.0, places=2)
        # MatchWidthOrHeight=0.81 -> (ref_w/3840)^0.19
        self.assertAlmostEqual(
            pvp_21_9["px_per_ui_unit"],
            2.010 * ((5040.0 / 3840.0) ** 0.19),
            places=3,
        )
        self.assertAlmostEqual(
            pvp_16_10["px_per_ui_unit"],
            2.010 * ((3456.0 / 3840.0) ** 0.19),
            places=3,
        )
        self.assertAlmostEqual(pvp_ui85["px_per_ui_unit"], 2.010 * 0.85, places=3)
        self.assertAlmostEqual(pvp_ui85["scale_factor"], 0.85, places=3)

        # EndOfDayScreen uses 3D perspective camera: strictly unaffected by ui_scale!
        eod_100 = slm.compute_scene_projection("EndOfDayScreen", aspect="16:9", ui_scale=1.0)
        eod_075 = slm.compute_scene_projection("EndOfDayScreen", aspect="16:9", ui_scale=0.75)
        eod_21_9 = slm.compute_scene_projection("EndOfDayScreen", aspect="21:9", ui_scale=0.75)
        self.assertAlmostEqual(eod_100["px_per_ui_unit"], eod_075["px_per_ui_unit"], places=6)
        self.assertAlmostEqual(eod_100["anchor_x"], eod_075["anchor_x"], places=6)
        self.assertAlmostEqual(eod_100["anchor_y_bottom"], eod_075["anchor_y_bottom"], places=6)
        self.assertAlmostEqual(eod_075["scale_factor"], 1.0, places=6)
        self.assertAlmostEqual(eod_100["px_per_ui_unit"], eod_21_9["px_per_ui_unit"], places=6)

        # CollectionsScreen & EndOfGameScreen scale linearly with ui_scale
        col_075 = slm.compute_scene_projection("CollectionsScreen", aspect="16:9", ui_scale=0.75)
        eog_090 = slm.compute_scene_projection("EndOfGameScreen", aspect="16:9", ui_scale=0.9)
        self.assertAlmostEqual(col_075["px_per_ui_unit"], 2.000 * 0.75, places=4)
        self.assertAlmostEqual(eog_090["px_per_ui_unit"], 2.0324 * 0.9, places=3)

    def test_guides_schema_and_end_of_day_day_text_precision(self) -> None:
        eod = slm.compute_scene_projection("EndOfDayScreen", aspect="16:9", ui_scale=1.0)
        day_guides = [g for g in eod["guides"] if g["kind"] == "circle"]
        self.assertEqual(len(day_guides), 1)
        day = day_guides[0]
        self.assertAlmostEqual(day["x"], 0.702, places=3)
        self.assertAlmostEqual(day["y"], 0.568, places=3)
        # Circle pixel width == pixel height
        self.assertAlmostEqual(day["w"] * eod["ref_w"], day["h"] * eod["ref_h"], places=1)

        # Unaffected by ui_scale, moves horizontally on 21:9
        eod_ui75 = slm.compute_scene_projection("EndOfDayScreen", aspect="16:9", ui_scale=0.75)
        self.assertAlmostEqual(eod_ui75["guides"][0]["x"], day["x"], places=6)
        eod_21_9 = slm.compute_scene_projection("EndOfDayScreen", aspect="21:9", ui_scale=1.0)
        self.assertLess(eod_21_9["guides"][0]["x"], day["x"])

        for sk in ("MainMenu", "PvpScreen", "EndOfDayScreen", "EndOfGameScreen", "CollectionsScreen"):
            proj = slm.compute_scene_projection(sk, aspect="16:9", ui_scale=1.0)
            for g in proj["guides"]:
                self.assertTrue({"label", "x", "y", "w", "h", "kind"}.issubset(g.keys()))
                self.assertIn(g["kind"], ("box", "circle", "line"))

    def test_auto_normalize_toggle_and_clamp_behavior(self) -> None:
        # Without bundle_metrics, toggling auto_normalize must visibly change non-MainMenu scale_factor
        for sk in ("PvpScreen", "EndOfDayScreen", "EndOfGameScreen", "CollectionsScreen"):
            norm_on = slm.compute_scene_projection(sk, auto_normalize=True)
            norm_off = slm.compute_scene_projection(sk, auto_normalize=False)
            self.assertAlmostEqual(norm_on["scale_factor"], 1.0, places=5)
            self.assertGreater(norm_off["scale_factor"], 1.15, msg=sk)

        # With measured bundle_metrics: normal ratio vs clamped ratio
        normal_bm = {
            "bundle_mm_scale": 0.222,
            "mm_compensation": 1.0,
            "ideal_mm_compensation": 1.0,
            "scenes": {
                "MainMenu": {"orig_local_pos": [0.0, 0.0, 0.0], "orig_local_scale_y": 0.222, "child_scale_y_ratio": 1.0, "parent_sign_x": 1.0},
                "PvpScreen": {"orig_local_pos": [0.0, 0.0, 0.0], "orig_local_scale_y": 0.333, "child_scale_y_ratio": 1.0, "parent_sign_x": 1.0},
            },
        }
        p_on = slm.compute_scene_projection("PvpScreen", bundle_metrics=normal_bm, auto_normalize=True)
        p_off = slm.compute_scene_projection("PvpScreen", bundle_metrics=normal_bm, auto_normalize=False)
        self.assertAlmostEqual(p_on["scale_factor"], 1.0, places=4)
        self.assertAlmostEqual(p_off["scale_factor"], 1.5, places=4)

        # Extreme scene enlargement (7x): inv_ratio=1/7=0.1428 clamped at 0.20 -> residual scale = 7*0.20 = 1.40
        extreme_bm = {
            "bundle_mm_scale": 0.05,
            "mm_compensation": 2.5,
            "ideal_mm_compensation": 0.222 / 0.05,
            "scenes": {
                "MainMenu": {"orig_local_pos": [0.0, 0.0, 0.0], "orig_local_scale_y": 0.20, "child_scale_y_ratio": 1.0, "parent_sign_x": 1.0},
                "PvpScreen": {"orig_local_pos": [0.0, 0.0, 0.0], "orig_local_scale_y": 1.40, "child_scale_y_ratio": 1.0, "parent_sign_x": 1.0},
            },
        }
        p_ext = slm.compute_scene_projection("PvpScreen", bundle_metrics=extreme_bm, auto_normalize=True)
        self.assertAlmostEqual(p_ext["scale_factor"], 1.40, places=4)
        self.assertAlmostEqual(p_ext["mm_compensation_ratio"], 2.5 / (0.222 / 0.05), places=5)

    def test_bundle_orig_local_pos_and_parent_sign_x_offset(self) -> None:
        base = slm.compute_scene_projection("PvpScreen", aspect="16:9", ui_scale=1.0)
        px_per_world = base["px_per_ui_unit"] * 100.0

        # 1) Bare orig_local_pos WITHOUT canonical_orig_local_pos MUST NOT double-count anchor offset!
        bm_bare = {
            "scenes": {
                "PvpScreen": {
                    "orig_local_pos": [0.84, -3.06, 0.0],
                    "orig_local_scale_y": 0.222,
                    "child_scale_y_ratio": 1.0,
                    "parent_sign_x": 1.0,
                }
            }
        }
        p_bare = slm.compute_scene_projection("PvpScreen", bundle_metrics=bm_bare)
        self.assertAlmostEqual(p_bare["anchor_x"], base["anchor_x"], places=6)
        self.assertAlmostEqual(p_bare["anchor_y_bottom"], base["anchor_y_bottom"], places=6)

        # 2) Same orig_local_pos as canonical Vanessa baseline -> exact zero delta
        bm_same = {
            "scenes": {
                "PvpScreen": {
                    "orig_local_pos": [0.84, -3.06, 0.0],
                    "canonical_orig_local_pos": [0.84, -3.06, 0.0],
                    "canonical_parent_sign_x": 1.0,
                    "orig_local_scale_y": 0.222,
                    "child_scale_y_ratio": 1.0,
                    "parent_sign_x": 1.0,
                }
            }
        }
        p_same = slm.compute_scene_projection("PvpScreen", bundle_metrics=bm_same)
        self.assertAlmostEqual(p_same["anchor_x"], base["anchor_x"], places=6)
        self.assertAlmostEqual(p_same["anchor_y_bottom"], base["anchor_y_bottom"], places=6)

        # 3) Explicit canonical baseline -> delta respects both parent_sign_x and canonical_parent_sign_x
        bm_pos = {
            "scenes": {
                "PvpScreen": {
                    "orig_local_pos": [1.0, -0.5, 0.0],
                    "canonical_orig_local_pos": [0.0, 0.0, 0.0],
                    "canonical_parent_sign_x": 1.0,
                    "orig_local_scale_y": 0.222,
                    "child_scale_y_ratio": 1.0,
                    "parent_sign_x": 1.0,
                }
            }
        }
        bm_neg = {
            "scenes": {
                "PvpScreen": {
                    "orig_local_pos": [1.0, -0.5, 0.0],
                    "canonical_orig_local_pos": [0.25, 0.5, 0.0],
                    "canonical_parent_sign_x": 1.0,
                    "orig_local_scale_y": 0.222,
                    "child_scale_y_ratio": 1.0,
                    "parent_sign_x": -1.0,
                }
            }
        }
        p_pos = slm.compute_scene_projection("PvpScreen", bundle_metrics=bm_pos)
        p_neg = slm.compute_scene_projection("PvpScreen", bundle_metrics=bm_neg)
        self.assertAlmostEqual(p_pos["anchor_x"] - base["anchor_x"], px_per_world, places=2)
        self.assertAlmostEqual(p_pos["anchor_y_bottom"] - base["anchor_y_bottom"], -0.5 * px_per_world, places=2)
        # ox*psign - cx0*canon_psign = (1.0 * -1.0) - (0.25 * 1.0) = -1.25
        self.assertAlmostEqual(p_neg["anchor_x"] - base["anchor_x"], -1.25 * px_per_world, places=2)
        self.assertAlmostEqual(p_neg["anchor_y_bottom"] - base["anchor_y_bottom"], -1.0 * px_per_world, places=2)


class TestBundleSceneMetricsAndStaticPreview(unittest.TestCase):
    def setUp(self) -> None:
        smc.clear_bundle_scene_metrics_cache()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        smc.clear_bundle_scene_metrics_cache()
        self._tmp.cleanup()

    def test_measure_bundle_scene_metrics_extraction_clamp_and_cache(self) -> None:
        bundle_file = self.tmp_path / "skin_mak_14a.bundle"
        bundle_file.write_bytes(b"fake-unity-bundle-bytes")

        fake_env = _build_fake_bundle_env(
            "Skin_MAK_14a",
            mm_scale_y=0.05,  # ideal=4.44, clamped to 2.5
            pvp_pos=(0.5, -0.25, 0.0),
            pvp_scale_y=0.30,
            pvp_child_scale_y=0.5,
            pvp_parent_sign_x=-1.0,
        )
        fake_unitypy = MagicMock()
        fake_unitypy.load.return_value = fake_env

        with patch.object(smc, "_unitypy", return_value=fake_unitypy):
            m1 = smc.measure_bundle_scene_metrics(bundle_file, "Skin_MAK_14a")
            self.assertIsNotNone(m1)
            assert m1 is not None
            self.assertEqual(m1["prefix"], "Skin_MAK_14a")
            self.assertAlmostEqual(m1["bundle_mm_scale"], 0.05, places=5)
            self.assertAlmostEqual(m1["mm_compensation"], 2.5, places=5)
            self.assertAlmostEqual(m1["ideal_mm_compensation"], 0.222 / 0.05, places=5)
            self.assertAlmostEqual(m1["mm_compensation_ratio"], 2.5 / (0.222 / 0.05), places=5)

            self.assertEqual(set(m1["scenes"].keys()), set(smc.BUNDLE_SCENE_NAMES))
            pvp = m1["scenes"]["PvpScreen"]
            self.assertEqual(pvp["orig_local_pos"], [0.5, -0.25, 0.0])
            self.assertAlmostEqual(pvp["orig_local_scale_y"], 0.30, places=5)
            self.assertAlmostEqual(pvp["child_scale_y_ratio"], 0.5, places=5)
            self.assertAlmostEqual(pvp["parent_sign_x"], -1.0, places=5)

            # Mutate returned dict and verify cache hit returns clean copy without re-loading bundle
            m1["scenes"]["PvpScreen"]["orig_local_pos"][0] = 999.0
            m2 = smc.measure_bundle_scene_metrics(bundle_file, "Skin_MAK_14a")
            self.assertIsNotNone(m2)
            assert m2 is not None
            self.assertEqual(m2["scenes"]["PvpScreen"]["orig_local_pos"][0], 0.5)
            self.assertEqual(fake_unitypy.load.call_count, 1)

            # Changing file size invalidates cache
            bundle_file.write_bytes(b"fake-unity-bundle-bytes-updated")
            _ = smc.measure_bundle_scene_metrics(bundle_file, "Skin_MAK_14a")
            self.assertEqual(fake_unitypy.load.call_count, 2)

        # Missing file safely returns None
        self.assertIsNone(smc.measure_bundle_scene_metrics(self.tmp_path / "missing.bundle", "Skin_MAK_14a"))

    def test_measure_bundle_scene_metrics_upper_clamp_and_missing_mm(self) -> None:
        bundle_large = self.tmp_path / "large.bundle"
        bundle_large.write_bytes(b"large-bundle")
        env_large = _build_fake_bundle_env("Skin_STE_15a", mm_scale_y=0.80)
        fake_unitypy = MagicMock()
        fake_unitypy.load.return_value = env_large
        with patch.object(smc, "_unitypy", return_value=fake_unitypy):
            m = smc.measure_bundle_scene_metrics(bundle_large, "Skin_STE_15a")
            assert m is not None
            self.assertAlmostEqual(m["mm_compensation"], 0.4, places=5)
            self.assertAlmostEqual(m["ideal_mm_compensation"], 0.222 / 0.80, places=5)
            self.assertAlmostEqual(m["mm_compensation_ratio"], 0.4 / (0.222 / 0.80), places=5)

        bundle_no_mm = self.tmp_path / "no_mm.bundle"
        bundle_no_mm.write_bytes(b"no-mm-bundle")
        env_no_mm = _build_fake_bundle_env("Skin_VAN_01a", mm_scale_y=0.0)
        fake_unitypy.load.return_value = env_no_mm
        with patch.object(smc, "_unitypy", return_value=fake_unitypy):
            m_none = smc.measure_bundle_scene_metrics(bundle_no_mm, "Skin_VAN_01a")
            assert m_none is not None
            self.assertIsNone(m_none["bundle_mm_scale"])
            self.assertAlmostEqual(m_none["mm_compensation"], 1.0, places=5)
            self.assertAlmostEqual(m_none["ideal_mm_compensation"], 1.0, places=5)
            self.assertAlmostEqual(m_none["mm_compensation_ratio"], 1.0, places=5)

    def test_spine_static_preview_mm_compensation_ratio(self) -> None:
        skel_json = self.tmp_path / "skeleton.json"
        skel_json.write_text(json.dumps({"skeleton": {"height": 1750.0}}), encoding="utf-8")
        pkg = smc.SpinePackage(
            root=self.tmp_path,
            json_path=skel_json,
            atlas_path=self.tmp_path / "skeleton.atlas",
            texture_path=self.tmp_path / "skeleton.png",
            version="4.2.43",
            animations=("idle",),
            skins=("default",),
            atlas_scale=1.0,
            width=512,
            height=512,
        )
        base = ssp.fallback_preview_metrics(pkg)
        clamped_bm = {
            "mm_compensation": 2.5,
            "ideal_mm_compensation": 4.44,
        }
        adjusted = ssp.fallback_preview_metrics(pkg, bundle_metrics=clamped_bm)
        self.assertAlmostEqual(
            adjusted.reference_pixels_per_spine_unit,
            base.reference_pixels_per_spine_unit * (2.5 / 4.44),
            places=6,
        )
        via_calc = ssp.calculate_preview_metrics(
            None, pkg, None, scale_multiplier=1.0, bundle_metrics=clamped_bm  # type: ignore[arg-type]
        )
        self.assertAlmostEqual(
            via_calc.reference_pixels_per_spine_unit,
            adjusted.reference_pixels_per_spine_unit,
            places=6,
        )


class TestLiteServiceAlignmentFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.ws_root = self.tmp_path / "workspaces"
        self.ws_root.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.tmp_path / "settings.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_spine_workspace(self, pack_id: str, *, spine_version: str = "4.2.43") -> StudioWorkspace:
        ws = StudioWorkspace.create(pack_id, root=self.ws_root, name=f"Pack {pack_id}")
        anim_dir = ws.directory / "animation"
        anim_dir.mkdir(parents=True, exist_ok=True)
        (anim_dir / "skeleton.json").write_text(
            json.dumps(
                {
                    "skeleton": {"spine": spine_version, "width": 800, "height": 1600},
                    "bones": [{"name": "root"}],
                    "slots": [],
                    "skins": [{"name": "default", "attachments": {}}],
                    "animations": {"idle": {}},
                }
            ),
            encoding="utf-8",
        )
        (anim_dir / "skeleton.atlas").write_text("skeleton.png\nsize:64,64\n", encoding="utf-8")
        Image.new("RGBA", (64, 64), (255, 255, 255, 255)).save(anim_dir / "skeleton.png")
        ws.state["animation"] = {
            "mode": "spine",
            "files": ["animation/skeleton.json", "animation/skeleton.atlas", "animation/skeleton.png"],
            "runtime_ready": False,
            "placement": {
                "animation": "idle",
                "root_x_offset": 0.0,
                "root_y_offset": 300.0,
                "scale_multiplier": 1.0,
            },
        }
        ws.save()
        return ws

    def _make_service(self):
        return (
            patch("core.lite_service.workspaces_root", return_value=self.ws_root),
            patch("core.lite_service.settings_path", return_value=self.settings_file),
            patch("core.lite_service.existing_install_record", return_value=None),
        )

    def test_r7a_live_portrait_disabled_marks_dirty_for_static_rebake(self) -> None:
        ws = self._create_spine_workspace("test.spine.liveflag")
        p1, p2, p3 = self._make_service()
        with p1, p2, p3:
            svc = LiteSkinService()
            self.assertTrue(svc.live_portrait_enabled)

            # Deployed spine pack with live_portrait_enabled=False must NOT hot-sync portrait changes
            svc._settings["live_portrait_enabled"] = False
            self.assertFalse(svc.live_portrait_enabled)
            with patch.object(svc, "_deployed_pack_map", return_value=({"test.spine.liveflag": "Vanessa"}, [], {})), \
                 patch.object(svc, "sync_live_trigger_config", return_value=True) as mock_sync:
                res = svc.save_skin_placement(
                    "test.spine.liveflag",
                    portrait={"offset_x": 15.0, "offset_y": -10.0, "scale": 1.2, "pop_out_top": True},
                )
                self.assertFalse(mock_sync.called)
                self.assertFalse(res["live_synced"])
                self.assertTrue(res["requires_reinstall"])
                reloaded = StudioWorkspace.load(ws.directory)
                self.assertTrue(reloaded.state.get("lite_settings_dirty"))

            # When live_portrait_enabled=True, portrait changes hot-sync without forcing reinstall
            reloaded.state["lite_settings_dirty"] = False
            reloaded.save()
            svc.invalidate_pack_cache("test.spine.liveflag", workspace_dir=ws.directory)
            svc._settings["live_portrait_enabled"] = True
            with patch.object(svc, "_deployed_pack_map", return_value=({"test.spine.liveflag": "Vanessa"}, [], {})), \
                 patch.object(svc, "sync_live_trigger_config", return_value=True) as mock_sync:
                res2 = svc.save_skin_placement(
                    "test.spine.liveflag",
                    portrait={"offset_x": 25.0, "offset_y": -5.0, "scale": 1.1, "pop_out_top": True},
                )
                self.assertTrue(mock_sync.called)
                self.assertTrue(res2["live_synced"])
                self.assertFalse(res2["requires_reinstall"])

    def test_r10_scale_lower_bound_015_accepted_and_014_rejected(self) -> None:
        self._create_spine_workspace("test.scale.bounds")
        p1, p2, p3 = self._make_service()
        with p1, p2, p3:
            svc = LiteSkinService()
            res = svc.save_skin_placement(
                "test.scale.bounds",
                portrait={"offset_x": 0.0, "offset_y": 0.0, "scale": 0.15},
                standing={"offset_x": 0.0, "offset_y": 0.0, "scale": 0.15},
            )
            self.assertAlmostEqual(res["portrait"]["scale"], 0.15, places=3)
            self.assertAlmostEqual(res["standing"]["scale"], 0.15, places=3)

            with self.assertRaises(ValueError):
                svc.save_skin_placement("test.scale.bounds", portrait={"offset_x": 0.0, "offset_y": 0.0, "scale": 0.14})
            with self.assertRaises(ValueError):
                svc.save_skin_placement("test.scale.bounds", standing={"offset_x": 0.0, "offset_y": 0.0, "scale": 0.14})
            with self.assertRaises(ValueError):
                svc.save_skin_placement("test.scale.bounds", portrait={"offset_x": 0.0, "offset_y": 0.0, "scale": 5.01})

            # Expanded bounds: Spine ±2500 / 5.0x, scene offsets ±2500 / 5.0x, portrait/standing ±1500 / 5.0x
            res_exp = svc.save_skin_placement(
                "test.scale.bounds",
                spine={"root_x_offset": 1800.0, "root_y_offset": -1600.0, "scale_multiplier": 4.8},
                scene_placements={"EndOfGameScreen": {"offset_x": 1200.0, "offset_y": -900.0, "scale_multiplier": 4.5}},
                portrait={"offset_x": 1200.0, "offset_y": -1100.0, "scale": 5.0},
                standing={"offset_x": -1200.0, "offset_y": 1100.0, "scale": 5.0},
            )
            self.assertAlmostEqual(res_exp["spine"]["root_x_offset"], 1800.0, places=1)
            self.assertAlmostEqual(res_exp["spine"]["root_y_offset"], -1600.0, places=1)
            self.assertAlmostEqual(res_exp["spine"]["scale_multiplier"], 4.8, places=3)
            self.assertAlmostEqual(res_exp["scene_placements"]["EndOfGameScreen"]["offset_x"], 1200.0, places=1)
            self.assertAlmostEqual(res_exp["scene_placements"]["EndOfGameScreen"]["offset_y"], -900.0, places=1)
            self.assertAlmostEqual(res_exp["scene_placements"]["EndOfGameScreen"]["scale_multiplier"], 4.5, places=3)
            self.assertAlmostEqual(res_exp["portrait"]["offset_x"], 1200.0, places=1)
            self.assertAlmostEqual(res_exp["portrait"]["scale"], 5.0, places=3)
            self.assertAlmostEqual(res_exp["standing"]["offset_x"], -1200.0, places=1)
            self.assertAlmostEqual(res_exp["standing"]["scale"], 5.0, places=3)

            import core.updater as updater_mod
            self.assertEqual(updater_mod.APP_VERSION, "3.2.10")
            self.assertEqual(updater_mod.GITHUB_REPO, "linzihong594/bazaar-skin-manager-lite")

    def test_r7b_and_r1_prepare_spine_preview_uses_converted_dir_and_scene_metrics(self) -> None:
        ws = self._create_spine_workspace("test.spine38.preview", spine_version="3.8.99")
        # Simulate import_spine_package converting Spine 3.8 JSON into animation-preview/normalized/
        # while a single-page atlas stays in animation-preview/
        preview_root = ws.directory / "animation-preview"
        norm_dir = preview_root / "normalized"
        norm_dir.mkdir(parents=True, exist_ok=True)
        converted_json = norm_dir / "skeleton.json"
        converted_json.write_text(
            json.dumps(
                {
                    "skeleton": {"spine": "4.2.43", "width": 800, "height": 1600},
                    "bones": [{"name": "root"}],
                    "slots": [],
                    "skins": [{"name": "default", "attachments": {}}],
                    "animations": {"idle": {}},
                }
            ),
            encoding="utf-8",
        )
        atlas_path = preview_root / "char.atlas"
        atlas_path.write_text("char.png\nsize:64,64\n", encoding="utf-8")
        tex_path = preview_root / "char.png"
        Image.new("RGBA", (64, 64), (255, 255, 255, 255)).save(tex_path)

        fake_pkg = smc.SpinePackage(
            root=preview_root,
            json_path=converted_json,
            atlas_path=atlas_path,
            texture_path=tex_path,
            version="4.2.43",
            animations=("idle",),
            skins=("default",),
            atlas_scale=1.0,
            width=64,
            height=64,
            source_version="3.8.99",
        )
        fake_runtime = SimpleNamespace(
            pages=[SimpleNamespace(path=tex_path)],
            animation_names=["idle"],
            slots_setup=[],
        )
        fake_metrics = {
            "prefix": "Skin_VAN_01a",
            "bundle_mm_scale": 0.222,
            "mm_compensation": 1.0,
            "ideal_mm_compensation": 1.0,
            "mm_compensation_ratio": 1.0,
            "scenes": {
                "MainMenu": {
                    "orig_local_pos": [0.84, -3.06, 0.0],
                    "orig_local_scale_y": 0.222,
                    "child_scale_y_ratio": 1.0,
                    "parent_sign_x": 1.0,
                }
            },
        }
        fake_bundle = self.tmp_path / "game" / "skin_van_01a.bundle"
        fake_bundle.parent.mkdir(parents=True, exist_ok=True)
        fake_bundle.write_bytes(b"bundle")
        fake_game = SimpleNamespace(game_dir=fake_bundle.parent, complete=True, build_id="test")

        captured_dirs: list[Path] = []

        def fake_compute_live_rule(anim_dir: Path, **_kwargs):
            captured_dirs.append(Path(anim_dir))
            # Verify both converted 4.2 json and mirrored atlas exist in anim_dir
            self.assertTrue((Path(anim_dir) / "skeleton.json").is_file())
            self.assertTrue((Path(anim_dir) / "char.atlas").is_file())
            return {"skel_dir": str(anim_dir), "animation": "idle", "rx_norm": 0.5, "ry_norm": 0.5, "ppu_norm": 0.001}

        p1, p2, p3 = self._make_service()
        with p1, p2, p3, \
             patch("spine_manager_core.import_spine_package", return_value=fake_pkg), \
             patch("spine_runtime.SpineSkeletonRuntime", return_value=fake_runtime), \
             patch("spine_manager_core._bundle_path", return_value=fake_bundle), \
             patch("spine_manager_core.measure_bundle_scene_metrics", return_value=fake_metrics), \
             patch("portrait_3d_generator.compute_live_portrait_rule", side_effect=fake_compute_live_rule):
            svc = LiteSkinService()
            with patch.object(svc, "resolve_game", return_value=fake_game):
                out = svc.prepare_spine_preview("test.spine38.preview", render_static_pose=False)
            self.assertEqual(len(captured_dirs), 1)
            self.assertEqual(captured_dirs[0].resolve(), norm_dir.resolve())
            self.assertIsNotNone(out["live_portrait_rule"])
            self.assertEqual(out["scene_metrics"], fake_metrics)
            self.assertEqual(
                out["scene_metrics"]["scenes"]["MainMenu"]["canonical_orig_local_pos"],
                [0.84, -3.06, 0.0],
            )
            mm_proj_base = slm.compute_scene_projection("MainMenu")
            mm_proj_van = slm.compute_scene_projection("MainMenu", bundle_metrics=out["scene_metrics"])
            self.assertAlmostEqual(mm_proj_van["anchor_x"], mm_proj_base["anchor_x"], places=6)
            self.assertAlmostEqual(mm_proj_van["anchor_y_bottom"], mm_proj_base["anchor_y_bottom"], places=6)

            # Without game dir, scene_metrics safely falls back to None
            with patch.object(svc, "resolve_game", return_value=None):
                out_no_game = svc.prepare_spine_preview("test.spine38.preview", render_static_pose=False)
            self.assertIsNone(out_no_game["scene_metrics"])


class TestModStudioStandingTransformContract(unittest.TestCase):
    def test_r9_deploy_assignments_forwards_uniform_and_expand_when_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = StudioWorkspace.create("test.standing.r9", root=tmp_path, name="Standing R9")
            standing_img = tmp_path / "src_standing.png"
            Image.new("RGBA", (300, 600), (100, 150, 200, 255)).save(standing_img)
            ws.import_visual("standing_overlay", standing_img)
            ws.state["lite_transforms"] = {
                "standing_overlay": {"offset_x": 12.0, "offset_y": -8.0, "scale": 1.25}
            }
            ws.save()

            calls_new: list[dict] = []

            def fake_transform_new(path, *, offset_x=0.0, offset_y=0.0, scale=1.0, uniform_offset=False, expand_canvas=False):
                calls_new.append(
                    {
                        "offset_x": offset_x,
                        "offset_y": offset_y,
                        "scale": scale,
                        "uniform_offset": uniform_offset,
                        "expand_canvas": expand_canvas,
                    }
                )
                return True

            target = ws.state["target"]
            with patch("portrait_frame.transform_standing_file_in_place", new=fake_transform_new), \
                 patch.object(StudioWorkspace, "deploy_many", return_value={"ok": True}):
                StudioWorkspace.deploy_assignments([(ws, target)])

            self.assertEqual(len(calls_new), 1)
            self.assertTrue(calls_new[0]["uniform_offset"])
            self.assertTrue(calls_new[0]["expand_canvas"])
            self.assertEqual(calls_new[0]["offset_x"], 12.0)

            # Legacy signature without uniform_offset/expand_canvas must also work cleanly
            calls_legacy: list[dict] = []

            def fake_transform_legacy(path, *, offset_x=0.0, offset_y=0.0, scale=1.0):
                calls_legacy.append({"offset_x": offset_x, "offset_y": offset_y, "scale": scale})
                return True

            with patch("portrait_frame.transform_standing_file_in_place", new=fake_transform_legacy), \
                 patch.object(StudioWorkspace, "deploy_many", return_value={"ok": True}):
                StudioWorkspace.deploy_assignments([(ws, target)])

            self.assertEqual(len(calls_legacy), 1)
            self.assertEqual(calls_legacy[0]["scale"], 1.25)


if __name__ == "__main__":
    unittest.main()
