#!/usr/bin/env python3
"""Unit tests for v3.2.5 fixes: orphan mod cleanup, fast hot-sync, and binding presets."""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))

import bazaar_skin_manager as bsm  # noqa: E402
import lite_service as ls  # noqa: E402
import portrait_3d_generator as p3d  # noqa: E402
import spine_manager_core as smc  # noqa: E402
import updater as upd  # noqa: E402
from mod_studio_core import StudioWorkspace  # noqa: E402


class TestOrphanModCleanup(unittest.TestCase):
    def test_prune_orphan_mod_dirs_keeps_active_orig_spine_and_unrelated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mods_dir = Path(tmp) / "mods"
            mods_dir.mkdir(parents=True)

            active_dir = mods_dir / "local.vanessa.active"
            active_dir.mkdir()
            (active_dir / "mod.json").write_text("{}", encoding="utf-8")

            stale_managed = mods_dir / "local.arknights.siege2.stale"
            stale_managed.mkdir()
            (stale_managed / "mod.json").write_text("{}", encoding="utf-8")

            stale_incbak = mods_dir / ".local.vanessa.incbak-123456"
            stale_incbak.mkdir()

            orig_spine = mods_dir / "_orig_spine"
            orig_spine.mkdir()
            (orig_spine / "keep.txt").write_text("keep", encoding="utf-8")

            unrelated = mods_dir / "my_custom_notes"
            unrelated.mkdir()
            (unrelated / "readme.txt").write_text("keep", encoding="utf-8")

            with patch.object(bsm, "mods_root", return_value=mods_dir):
                removed = bsm._prune_orphan_mod_dirs({str(active_dir.resolve()).casefold()})

            removed_names = {p.name for p in removed}
            self.assertEqual(removed_names, {"local.arknights.siege2.stale", ".local.vanessa.incbak-123456"})
            self.assertTrue(active_dir.is_dir())
            self.assertTrue(orig_spine.is_dir())
            self.assertTrue(unrelated.is_dir())
            self.assertFalse(stale_managed.exists())
            self.assertFalse(stale_incbak.exists())


class TestFastHotSync(unittest.TestCase):
    def test_sync_live_trigger_config_reuses_existing_live_portrait_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            game_dir = Path(tmp) / "game"
            (data_dir / "workspaces").mkdir(parents=True)
            (data_dir / "mods").mkdir(parents=True)
            (data_dir / "manager").mkdir(parents=True)
            cfg_dir = game_dir / "BepInEx" / "config"
            cfg_dir.mkdir(parents=True)
            plugin_dir = game_dir / "BepInEx" / "plugins" / "BazaarSkinManagerRuntime"
            plugin_dir.mkdir(parents=True)

            # Create two minimal Spine workspaces and deployed pack dirs
            for pid, pfx, hero, skin, aid in (
                ("pack.van.one", "Skin_VAN_01a", "Vanessa", "Skin_VAN_01/A", "vanessa-default"),
                ("pack.mak.two", "Skin_MAK_01a", "Mak", "Skin_MAK_01/A", "mak-default"),
            ):
                ws = StudioWorkspace.create(pid, root=data_dir / "workspaces", name=pid, hero=hero, skin=skin)
                anim_dir = ws.directory / "animation"
                anim_dir.mkdir(parents=True, exist_ok=True)
                (anim_dir / "c.json").write_text('{"skeleton":{"spine":"4.2.43"}}', encoding="utf-8")
                (anim_dir / "c.atlas").write_text("c.png\n", encoding="utf-8")
                (anim_dir / "c.png").write_bytes(b"png")
                ws.state["animation"] = {
                    "mode": "spine",
                    "files": ["animation/c.json", "animation/c.atlas", "animation/c.png"],
                    "placement": {"animation": "idle", "root_x_offset": 0.0, "root_y_offset": 0.0, "scale_multiplier": 1.0},
                    "scene_placements": {"EndOfGameScreen": {"offset_x": 100.0, "offset_y": -50.0, "scale_multiplier": 1.2}},
                }
                ws.save()

                dep_anim = data_dir / "mods" / pid / "animation"
                dep_anim.mkdir(parents=True, exist_ok=True)

            # Pre-seed existing bazaar-spine-triggers.cfg with valid @live_portrait rules
            van_anim = (data_dir / "mods" / "pack.van.one" / "animation").resolve()
            mak_anim = (data_dir / "mods" / "pack.mak.two" / "animation").resolve()
            cfg_path = cfg_dir / bsm.SPINE_TRIGGER_CONFIG_FILENAME
            cfg_path.write_text(
                f"@live_portrait.Skin_VAN_01a={van_anim}|Idle|0.500000|0.800000|0.00250000|0.0|0.0|1.000|\n"
                f"@live_portrait.Skin_MAK_01a={mak_anim}|Idle|0.500000|0.800000|0.00250000|0.0|0.0|1.000|\n",
                encoding="utf-8",
            )

            record = {
                "game": {"game_dir": str(game_dir)},
                "packs": [
                    {
                        "id": "pack.van.one",
                        "source_pack": {"id": "pack.van.one"},
                        "target": {"hero": "Vanessa", "skin": "Skin_VAN_01/A"},
                        "path": str(data_dir / "mods" / "pack.van.one"),
                    },
                    {
                        "id": "pack.mak.two",
                        "source_pack": {"id": "pack.mak.two"},
                        "target": {"hero": "Mak", "skin": "Skin_MAK_01/A"},
                        "path": str(data_dir / "mods" / "pack.mak.two"),
                    },
                ],
                "spine_replacements": [
                    {"adapter_id": "vanessa-default", "target": {"hero": "Vanessa", "skin": "Skin_VAN_01/A", "prefix": "Skin_VAN_01a"}},
                    {"adapter_id": "mak-default", "target": {"hero": "Mak", "skin": "Skin_MAK_01/A", "prefix": "Skin_MAK_01a"}},
                ],
            }
            (data_dir / "manager" / "install-manifest.json").write_text(json.dumps(record), encoding="utf-8")

            with patch.object(ls, "workspaces_root", return_value=data_dir / "workspaces"), \
                 patch.object(ls, "settings_path", return_value=data_dir / "settings.json"), \
                 patch.object(ls, "manager_root", return_value=data_dir / "manager"), \
                 patch.object(ls, "mods_root", return_value=data_dir / "mods"), \
                 patch.object(ls, "existing_install_record", return_value=record), \
                 patch.object(ls, "is_game_running", return_value=True), \
                 patch.object(p3d, "compute_live_portrait_rule", side_effect=AssertionError("Must not recompute unchanged portraits")) as mock_lp:
                svc = ls.LiteSkinService()
                svc.sync_live_trigger_config(changed_pack_id="pack.van.one", portrait_changed=False)
                self.assertEqual(mock_lp.call_count, 0)

            updated_cfg = cfg_path.read_text(encoding="utf-8")
            self.assertIn("@live_portrait.Skin_VAN_01a=", updated_cfg)
            self.assertIn("@live_portrait.Skin_MAK_01a=", updated_cfg)
            self.assertIn("@scene.Skin_VAN_01a.EndOfGameScreen=100.0,-50.0,1.200", updated_cfg)


class TestBindingPresets(unittest.TestCase):
    def test_export_and_import_binding_preset_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ws_root = data_dir / "workspaces"
            ws_root.mkdir(parents=True)
            preset_path = Path(tmp) / "preset.json"

            ws_van = StudioWorkspace.create("pack.ines", root=ws_root, name="伊内丝", hero="Vanessa", skin="Skin_VAN_01/A")
            ws_van.state["source_zip_sha256"] = "abcdef123456"
            ws_van.state["animation"] = {
                "mode": "spine",
                "files": ["animation/c.json"],
                "placement": {"animation": "idle", "root_x_offset": 120.0, "root_y_offset": -80.0, "scale_multiplier": 1.6},
                "scene_placements": {"EndOfGameScreen": {"offset_x": 850.0, "offset_y": 20.0, "scale_multiplier": 2.1}},
            }
            ws_van.state["lite_transforms"] = {"portrait_gameplay": {"offset_x": 15.0, "offset_y": -10.0, "scale": 1.25, "pop_out_top": True}}
            ws_van.save()

            with patch.object(ls, "workspaces_root", return_value=ws_root), \
                 patch.object(ls, "settings_path", return_value=data_dir / "settings.json"), \
                 patch.object(ls, "manager_root", return_value=data_dir / "manager"), \
                 patch.object(ls, "mods_root", return_value=data_dir / "mods"):
                svc = ls.LiteSkinService()
                svc.add_custom_skin_slot("vanessa-skin_van_20a")
                svc._settings["enabled_packs"] = {
                    "vanessa-skin_van_20a": "pack.ines",
                    "mak-default": "pack.missing_one",
                }
                svc._settings["pvp_player_only"] = True
                svc.save_settings()

                # Also create a real missing pack entry in preset JSON
                summary = svc.export_binding_preset(preset_path, name="我的配置")
                self.assertEqual(summary["binding_count"], 2)
                self.assertEqual(summary["placement_count"], 1)

                # Reset service state & change pack placement to verify restoration
                ws_van.state["animation"]["placement"]["root_x_offset"] = 0.0
                ws_van.state["animation"]["scene_placements"] = {}
                ws_van.save()
                svc.invalidate_pack_cache("pack.ines", workspace_dir=ws_van.directory)
                svc._settings["custom_skin_slots"] = []
                svc._settings["enabled_packs"] = {}
                svc.save_settings()

                report = svc.import_binding_preset(preset_path, apply_placements=True, replace_existing=True)
                self.assertEqual(report["preset_name"], "我的配置")
                self.assertEqual(report["applied_count"], 1)
                self.assertEqual(report["restored_placements"], 1)
                self.assertEqual(len(report["missing"]), 1)
                self.assertEqual(report["missing"][0]["pack_id"], "pack.missing_one")
                self.assertIn("vanessa-skin_van_20a", svc._settings["custom_skin_slots"])
                self.assertEqual(svc._settings["enabled_packs"]["vanessa-skin_van_20a"], "pack.ines")

                reloaded = StudioWorkspace.load(ws_van.directory)
                self.assertAlmostEqual(reloaded.state["animation"]["placement"]["root_x_offset"], 120.0, places=1)
                self.assertAlmostEqual(
                    reloaded.state["animation"]["scene_placements"]["EndOfGameScreen"]["offset_x"],
                    850.0,
                    places=1,
                )
                self.assertTrue(reloaded.state["lite_settings_dirty"])
                self.assertEqual(upd.APP_VERSION, "3.2.12")


class TestV326Fixes(unittest.TestCase):
    def test_logger_defined_and_incremental_install_prunes_orphan_without_name_error(self) -> None:
        self.assertIsInstance(bsm.LOGGER, logging.Logger)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            (game_dir / "TheBazaar_Data").mkdir(parents=True)
            (game_dir / "TheBazaar.exe").write_bytes(b"exe")
            (game_dir / "BepInEx" / "core").mkdir(parents=True)
            (game_dir / "BepInEx" / "config").mkdir(parents=True)
            runtime_dll = root / "BazaarSkinManager.Runtime.dll"
            runtime_dll.write_bytes(b"runtime-dll")

            data_dir = root / "data"
            mods_dir = data_dir / "mods"
            mgr_dir = data_dir / "manager"
            mods_dir.mkdir(parents=True)
            mgr_dir.mkdir(parents=True)

            kept_dir = mods_dir / "local.vanessa.kept"
            kept_dir.mkdir()
            kept_manifest = {
                "id": "local.vanessa.kept",
                "version": "1.0.0",
                "target": {"hero": "Vanessa", "skin_name_contains": "Skin_VAN_01"},
                "adapter": {"id": "vanessa-default"},
                "animation": {"mode": "none"},
            }
            (kept_dir / "mod.json").write_text(json.dumps(kept_manifest), encoding="utf-8")

            orphan_dir = mods_dir / "local.old.orphan"
            orphan_dir.mkdir()
            (orphan_dir / "mod.json").write_text("{}", encoding="utf-8")

            game = bsm.GameInstall(
                game_dir=game_dir,
                manifest=None,
                build_id="1",
                complete=True,
            )
            inc_state = {
                "kept_pack_records": [
                    {
                        "id": "local.vanessa.kept",
                        "version": "1.0.0",
                        "path": str(kept_dir),
                        "target": {"hero": "Vanessa", "skin_name_contains": "Skin_VAN_01"},
                        "manifest_sha256": bsm.sha256_file(kept_dir / "mod.json"),
                    }
                ],
                "kept_spine_replacements": [],
                "kept_native_patches": [],
                "dirty_native_patches": [],
                "removed_pack_paths": [],
                "previous_catalog_patch": None,
            }
            with patch.object(bsm, "mods_root", return_value=mods_dir), \
                 patch.object(bsm, "manager_root", return_value=mgr_dir), \
                 patch.object(bsm, "existing_install_record", return_value={}), \
                 patch.object(bsm, "ensure_bepinex", return_value={"version": "5.4.23.5", "installed": False}), \
                 patch.object(bsm, "sync_spine_trigger_plugin", return_value=None), \
                 patch.object(bsm, "repair_inherited_acl", return_value=None), \
                 patch.object(bsm, "runtime_compatibility_payload", return_value={"ok": True}), \
                 patch.object(bsm, "runtime_release_info", return_value={"version": "1.0", "source_path": str(runtime_dll), "sha256": bsm.sha256_file(runtime_dll)}), \
                 patch.object(bsm, "fingerprint", return_value={"app_id": "1617400", "complete": True, "files": {}}), \
                 self.assertLogs(bsm.LOGGER.name, level="INFO") as log_ctx:
                bsm.install_many(
                    runtime_dll,
                    [],
                    game,
                    spine_requests=[],
                    incremental_state=inc_state,
                )

            self.assertFalse(orphan_dir.exists())
            self.assertTrue(kept_dir.is_dir())
            self.assertTrue(any("local.old.orphan" in msg for msg in log_ctx.output))

    def test_spine_cache_stores_source_sha256_and_restores_orig_after_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr_dir = root / "manager"
            cache_dir = mgr_dir / "spine-bundle-cache"
            orig_export = root / "mods" / "_orig_spine"
            src_sha = "deadbeef" * 8
            prefix = "Skin_VAN_01a"

            src_orig = orig_export / prefix
            src_orig.mkdir(parents=True)
            for name in smc._ORIG_SPINE_FILES:
                (src_orig / name).write_bytes(f"data-{name}".encode("utf-8"))

            staged_bundle = root / "staged.bundle"
            staged_bundle.write_bytes(b"fake-unity-bundle-bytes")
            out_sha = bsm.sha256_file(staged_bundle)

            with patch.object(smc, "manager_root", return_value=mgr_dir):
                smc._store_cached_spine_bundle(
                    "cachekey01",
                    prefix,
                    staged_bundle,
                    {
                        "source_crc32": 111,
                        "output_crc32": 222,
                        "output_sha256": out_sha,
                        "automatic_scale": 1.0,
                        "final_scale": 1.25,
                    },
                    source_sha256=src_sha,
                    orig_export_dir=orig_export,
                )
                meta = json.loads((cache_dir / "cachekey01.json").read_text(encoding="utf-8"))
                self.assertEqual(meta.get("source_sha256"), src_sha)

                smc.prune_spine_bundle_cache(cache_dir)
                self.assertTrue((cache_dir / "orig" / src_sha / prefix).is_dir())

                # Simulate 一键还原 removing _orig_spine
                import shutil
                shutil.rmtree(orig_export)
                self.assertFalse(src_orig.exists())

                restored_bundle = root / "restored.bundle"
                hit = smc._try_load_cached_spine_bundle(
                    "cachekey01",
                    restored_bundle,
                    orig_export,
                    source_sha256=src_sha,
                )
                self.assertIsNotNone(hit)
                hit_prefix, hit_res = hit
                self.assertEqual(hit_prefix, prefix)
                self.assertTrue(hit_res["cache_hit"])
                self.assertEqual(restored_bundle.read_bytes(), b"fake-unity-bundle-bytes")
                for name in smc._ORIG_SPINE_FILES:
                    self.assertTrue((src_orig / name).is_file())

    def test_prune_spine_bundle_cache_preserves_orig_for_legacy_meta_without_source_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "spine-bundle-cache"
            cache_dir.mkdir(parents=True)
            legacy_meta = {
                "cache_version": smc.SPINE_BUNDLE_CACHE_VERSION,
                "prefix": "Skin_VAN_01a",
                "source_crc32": 1,
                "output_crc32": 2,
                "output_sha256": "abc",
                "automatic_scale": 1.0,
                "final_scale": 1.0,
            }
            (cache_dir / "legacy.json").write_text(json.dumps(legacy_meta), encoding="utf-8")
            (cache_dir / "legacy.bundle").write_bytes(b"bundle")
            orig_dir = cache_dir / "orig" / ("a" * 64) / "Skin_VAN_01a"
            orig_dir.mkdir(parents=True)
            (orig_dir / "orig.skel").write_bytes(b"skel")

            smc.prune_spine_bundle_cache(cache_dir)
            self.assertTrue(orig_dir.is_dir())
            self.assertTrue((orig_dir / "orig.skel").is_file())

    def test_parse_live_portrait_rules_and_incremental_install_reuses_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            (game_dir / "TheBazaar_Data").mkdir(parents=True)
            (game_dir / "TheBazaar.exe").write_bytes(b"exe")
            cfg_dir = game_dir / "BepInEx" / "config"
            cfg_dir.mkdir(parents=True)
            (game_dir / "BepInEx" / "core").mkdir(parents=True)
            runtime_dll = root / "BazaarSkinManager.Runtime.dll"
            runtime_dll.write_bytes(b"runtime-dll")

            data_dir = root / "data"
            mods_dir = data_dir / "mods"
            mgr_dir = data_dir / "manager"
            kept_dir = mods_dir / "local.vanessa.spine"
            anim_dir = kept_dir / "animation"
            anim_dir.mkdir(parents=True)
            mgr_dir.mkdir(parents=True)

            kept_manifest = {
                "id": "local.vanessa.spine",
                "version": "1.0.0",
                "target": {"hero": "Vanessa", "skin_name_contains": "Skin_VAN_01"},
                "adapter": {"id": "vanessa-default"},
                "animation": {"mode": "spine", "files": ["animation/c.json"]},
            }
            (kept_dir / "mod.json").write_text(json.dumps(kept_manifest), encoding="utf-8")

            cfg_path = cfg_dir / bsm.SPINE_TRIGGER_CONFIG_FILENAME
            cfg_path.write_text(
                f"@live_portrait.Skin_VAN_01a={anim_dir.resolve()}|Idle|0.500000|0.800000|0.00250000|12.5|-4.0|1.250|bg,fg\n",
                encoding="utf-8",
            )
            parsed = bsm.parse_live_portrait_rules_from_cfg(cfg_path)
            self.assertIn("Skin_VAN_01a", parsed)
            self.assertAlmostEqual(parsed["Skin_VAN_01a"]["offset_x"], 12.5)
            self.assertAlmostEqual(parsed["Skin_VAN_01a"]["offset_y"], -4.0)
            self.assertAlmostEqual(parsed["Skin_VAN_01a"]["scale"], 1.25)
            self.assertEqual(parsed["Skin_VAN_01a"]["hide_slots"], ["bg", "fg"])

            game = bsm.GameInstall(
                game_dir=game_dir,
                manifest=None,
                build_id="1",
                complete=True,
            )
            inc_state = {
                "kept_pack_records": [
                    {
                        "id": "local.vanessa.spine",
                        "version": "1.0.0",
                        "path": str(kept_dir),
                        "target": {"hero": "Vanessa", "skin_name_contains": "Skin_VAN_01"},
                        "manifest_sha256": bsm.sha256_file(kept_dir / "mod.json"),
                    }
                ],
                "kept_spine_replacements": [
                    {
                        "adapter_id": "vanessa-default",
                        "target": {"hero": "Vanessa", "skin": "Skin_VAN_01/A", "prefix": "Skin_VAN_01a"},
                    }
                ],
                "kept_native_patches": [],
                "dirty_native_patches": [],
                "removed_pack_paths": [],
                "previous_catalog_patch": None,
            }
            captured: dict = {}

            def _fake_sync(_game, _spines, **kwargs):
                captured["live_portrait_rules"] = kwargs.get("live_portrait_rules")
                return None

            with patch.object(bsm, "mods_root", return_value=mods_dir), \
                 patch.object(bsm, "manager_root", return_value=mgr_dir), \
                 patch.object(bsm, "existing_install_record", return_value={}), \
                 patch.object(bsm, "ensure_bepinex", return_value={"version": "5.4.23.5", "installed": False}), \
                 patch.object(bsm, "sync_spine_trigger_plugin", side_effect=_fake_sync), \
                 patch.object(bsm, "repair_inherited_acl", return_value=None), \
                 patch.object(bsm, "runtime_compatibility_payload", return_value={"ok": True}), \
                 patch.object(bsm, "runtime_release_info", return_value={"version": "1.0", "source_path": str(runtime_dll), "sha256": bsm.sha256_file(runtime_dll)}), \
                 patch.object(bsm, "fingerprint", return_value={"app_id": "1617400", "complete": True, "files": {}}), \
                 patch.object(p3d, "compute_live_portrait_rule", side_effect=AssertionError("Should reuse existing rule")) as mock_lp:
                bsm.install_many(
                    runtime_dll,
                    [],
                    game,
                    spine_requests=[],
                    portrait_transforms={"vanessa-default": {"offset_x": 12.5, "offset_y": -4.0, "scale": 1.25}},
                    incremental_state=inc_state,
                )
                self.assertEqual(mock_lp.call_count, 0)

            self.assertIn("Skin_VAN_01a", captured["live_portrait_rules"])
            self.assertEqual(captured["live_portrait_rules"]["Skin_VAN_01a"]["hide_slots"], ["bg", "fg"])

    def test_trigger_plugin_urp_and_cache_hardening_source_checks(self) -> None:
        trig_dir = ROOT / "src" / "BazaarSpineTrigger"
        plugin_cs = (trig_dir / "Plugin.cs").read_text(encoding="utf-8")
        live_cs = (trig_dir / "LiveSpinePortraitSystem.cs").read_text(encoding="utf-8")
        opp_cs = (trig_dir / "SpineOpponentRestorer.cs").read_text(encoding="utf-8")
        diag_cs = (trig_dir / "GlobalPerfDiagnostics.cs").read_text(encoding="utf-8")
        cfg_cs = (trig_dir / "TriggerConfig.cs").read_text(encoding="utf-8")

        self.assertIn('PluginVersion = "1.8.8"', plugin_cs)
        self.assertIn("AudioListenerCheckInterval = 2.0f", plugin_cs)
        self.assertIn("GlobalPerfDiagnostics.Initialize", plugin_cs)
        self.assertIn("GlobalPerfDiagnostics.SyncWithConfig", plugin_cs)
        self.assertIn("GlobalPerfDiagnostics.OnSceneLoaded", plugin_cs)
        self.assertIn("Graphics.ExecuteCommandBuffer", live_cs)
        self.assertIn("GetGPUProjectionMatrix(StageOrthoProj, false)", live_cs)
        self.assertIn("ClearRenderTarget(false, true", live_cs)
        self.assertIn("PlanC CmdBuf", live_cs)
        self.assertIn("MaxStepMs", live_cs)
        self.assertNotIn("AddComponent<Camera>", live_cs)
        self.assertIn("MaxCachedLiveAssets = 2", live_cs)
        self.assertIn("MaxPreloadedDirs = 4", live_cs)
        self.assertIn("MaxCachedOriginalAssets = 4", opp_cs)
        self.assertIn("24L * 1024 * 1024", opp_cs)
        self.assertIn("class GlobalPerfDiagnostics", diag_cs)
        self.assertIn("SyncWithConfig", diag_cs)
        self.assertIn("TriggerConfig.PerfDiagEnabled", diag_cs)
        self.assertIn("Chainloader.PluginInfos", diag_cs)
        self.assertIn("PERIODIC SUMMARY", diag_cs)
        self.assertIn("[PerfDiag] HITCH", diag_cs)
        self.assertNotIn("GetAsyncKeyState", diag_cs)
        self.assertNotIn("DrawHud", diag_cs)
        self.assertIn("PerfDiagEnabled", cfg_cs)
        self.assertIn('"@perf_diag"', cfg_cs)

    def test_configure_runtime_mods_root_raises_ui_rescan_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            cfg_dir = game_dir / "BepInEx" / "config"
            cfg_dir.mkdir(parents=True)
            mods_dir = root / "mods"
            mods_dir.mkdir()
            game = bsm.GameInstall(
                game_dir=game_dir,
                manifest=None,
                build_id="1",
                complete=True,
            )
            cfg_path = cfg_dir / bsm.RUNTIME_CONFIG_FILENAME
            with patch.object(bsm, "mods_root", return_value=mods_dir):
                # 1. Fresh config defaults to UiRescanSeconds = 10
                bsm.configure_runtime_mods_root(game)
                self.assertIn("UiRescanSeconds = 10", cfg_path.read_text(encoding="utf-8"))

                # 2. Legacy UiRescanSeconds = 2 upgrades to 10
                cfg_path.write_text(
                    "[General]\nEnabled = true\nModsRoot = old\nUiRescanSeconds = 2\n",
                    encoding="utf-8",
                )
                bsm.configure_runtime_mods_root(game)
                text = cfg_path.read_text(encoding="utf-8")
                self.assertIn("UiRescanSeconds = 10", text)
                self.assertNotIn("UiRescanSeconds = 2\n", text)

                # 3. Missing UiRescanSeconds is appended as 10
                cfg_path.write_text(
                    "[General]\nEnabled = true\nModsRoot = old",
                    encoding="utf-8",
                )
                bsm.configure_runtime_mods_root(game)
                text = cfg_path.read_text(encoding="utf-8")
                self.assertIn("UiRescanSeconds = 10", text)

                # 4. Custom user value > 2 is preserved
                cfg_path.write_text(
                    "[General]\nEnabled = true\nModsRoot = old\nUiRescanSeconds = 15\n",
                    encoding="utf-8",
                )
                bsm.configure_runtime_mods_root(game)
                text = cfg_path.read_text(encoding="utf-8")
                self.assertIn("UiRescanSeconds = 15", text)

    def test_updater_retargets_shortcuts_inside_replaced_block_and_startup_noop_non_win(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "大巴扎's工具"
            app_dir.mkdir(parents=True)
            old_exe = app_dir / "BazaarSkinManagerLite-v3.2.8.exe"
            old_exe.write_bytes(b"MZ" + b"\x00" * 64)
            new_exe = root / "updates" / "BazaarSkinManagerLite-v3.2.9.exe"
            new_exe.parent.mkdir(parents=True)
            new_exe.write_bytes(b"MZ" + b"\x00" * 64)

            with patch.object(upd, "updates_dir", return_value=root / "updates"), \
                 patch.object(upd.subprocess, "Popen") as mock_popen:
                ps_path = upd.launch_self_replace_updater(
                    new_exe,
                    target_exe_override=old_exe,
                    wait_pids_override=[999999],
                    relaunch=True,
                    new_version="3.2.9",
                )
                self.assertTrue(mock_popen.called)

            ps_text = ps_path.read_text(encoding="utf-8-sig")
            idx_if = ps_text.index("if ($replaced) {")
            idx_else = ps_text.index("} else {")
            idx_wsh = ps_text.index("WScript.Shell")
            idx_start = ps_text.index("Start-Process -FilePath $dst")
            self.assertTrue(idx_if < idx_wsh < idx_start < idx_else)
            for folder_token in (
                "CommonDesktopDirectory",
                "Programs",
                "TaskBar",
                "StartMenu",
                "TargetPath",
                "WorkingDirectory",
                "IconLocation",
                "大巴扎''s工具",
            ):
                self.assertIn(folder_token, ps_text)
            self.assertIn("Write-UpdLog ('Updated shortcut: '", ps_text)

            with patch.object(upd, "is_frozen_exe", return_value=False):
                self.assertFalse(upd.retarget_app_shortcuts())


if __name__ == "__main__":
    unittest.main()
