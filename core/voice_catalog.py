#!/usr/bin/env python3
"""Voice slot metadata, skin pack voice library discovery, and PCM16 WAV helpers."""

from __future__ import annotations

import json
import os
import re
import stat
import struct
import sys
import threading
import wave
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class VoiceSlotMeta:
    logical_slot: str
    display_name: str
    description: str
    group: str


# Ordered intuitively for players: Menu -> PvP -> PvE/Run -> In-match interactions
VOICE_SLOT_ORDER: tuple[VoiceSlotMeta, ...] = (
    VoiceSlotMeta(
        "Menu.CharacterSelect",
        "选择角色（菜单）",
        "在大厅角色选择界面选中该英雄时播放",
        "菜单",
    ),
    VoiceSlotMeta(
        "Menu.EquipMusic",
        "装备外观（菜单）",
        "在菜单切换该角色外观或音乐时播放",
        "菜单",
    ),
    VoiceSlotMeta(
        "PvP_Intro.Left",
        "PvP 开战亮相（己方）",
        "PvP 对战开始展示己方英雄时播放",
        "PvP 对战",
    ),
    VoiceSlotMeta(
        "PvP_Intro.Right",
        "PvP 开战亮相（对手侧）",
        "PvP 对战开始展示右侧英雄时播放",
        "PvP 对战",
    ),
    VoiceSlotMeta(
        "PvP_VictoryDefeat.Victory",
        "PvP 战斗胜利",
        "赢得一场 PvP 玩家对战时播放",
        "PvP 对战",
    ),
    VoiceSlotMeta(
        "PvP_VictoryDefeat.Defeat",
        "PvP 战斗失败",
        "输掉一场 PvP 玩家对战时播放",
        "PvP 对战",
    ),
    VoiceSlotMeta(
        "PvE_VictoryDefeat.Victory",
        "PvE 战斗胜利",
        "击败野怪或事件敌人时播放",
        "战斗与结算",
    ),
    VoiceSlotMeta(
        "PvE_VictoryDefeat.Defeat",
        "PvE 战斗失败",
        "败给野怪或事件敌人时播放",
        "战斗与结算",
    ),
    VoiceSlotMeta(
        "Run_VictoryDefeat.Perfect",
        "整局完美胜利",
        "满声望完美达成 10 胜通关时播放",
        "战斗与结算",
    ),
    VoiceSlotMeta(
        "Run_VictoryDefeat.Victory",
        "整局胜利",
        "达成 10 胜完成本局游戏时播放",
        "战斗与结算",
    ),
    VoiceSlotMeta(
        "Run_VictoryDefeat.Defeat",
        "整局失败",
        "声望耗尽结束本局游戏时播放",
        "战斗与结算",
    ),
    VoiceSlotMeta(
        "MultiClick.default",
        "连续点击角色",
        "局内多次点击英雄头像时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "Idle.default",
        "局内待机闲置",
        "局内长时间未操作时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "Hit_React.default",
        "受击反应",
        "战斗中英雄受到伤害时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "Last_Life.default",
        "残血保命",
        "声望见底触发最后一线生机时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "Level_Up.default",
        "英雄升级",
        "角色等级提升时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "Upgrade.default",
        "物品/技能升级",
        "合成或升级物品与技能时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "No_Buy_Gold.default",
        "金币不足",
        "尝试购买物品但金币不足时播放",
        "局内互动",
    ),
    VoiceSlotMeta(
        "No_Buy_Space.default",
        "背包空间不足",
        "尝试购买物品但栏位不足时播放",
        "局内互动",
    ),
)

VOICE_SLOT_META_BY_ID: dict[str, VoiceSlotMeta] = {
    item.logical_slot: item for item in VOICE_SLOT_ORDER
}

VOICE_LIBRARY_DIRS = ("audio", "voices", "voice_library", "audio_library", "sound")
VOICE_CATALOG_FILES = ("voice-library.json", "audio-library.json", "voices.json")

_VOICE_CACHE_MAX_PACKS = 512
_WAV_DURATION_CACHE_MAX = 4096
# Share cache state even if loaded under both 'voice_catalog' and 'core.voice_catalog'
_PEER_VOICE_MOD = sys.modules.get("voice_catalog") or sys.modules.get("core.voice_catalog")
if _PEER_VOICE_MOD is not None and hasattr(_PEER_VOICE_MOD, "_VOICE_CACHE_LOCK"):
    _VOICE_CACHE_LOCK = _PEER_VOICE_MOD._VOICE_CACHE_LOCK
    _VOICE_COUNT_CACHE = _PEER_VOICE_MOD._VOICE_COUNT_CACHE
    _VOICE_DISCOVER_CACHE = _PEER_VOICE_MOD._VOICE_DISCOVER_CACHE
    _WAV_DURATION_CACHE = _PEER_VOICE_MOD._WAV_DURATION_CACHE
else:
    _VOICE_CACHE_LOCK = threading.RLock()
    # ws_key -> (tracked_dirs, snapshot, count)
    _VOICE_COUNT_CACHE: OrderedDict[str, tuple[tuple[str, ...], tuple, int]] = OrderedDict()
    # ws_key -> (tracked_dirs, snapshot, tuple[VoiceItem, ...])
    _VOICE_DISCOVER_CACHE: OrderedDict[str, tuple[tuple[str, ...], tuple, tuple["VoiceItem", ...]]] = OrderedDict()
    # (abs_path_str, mtime_ns, size) -> duration_sec
    _WAV_DURATION_CACHE: OrderedDict[tuple[str, int, int], float | None] = OrderedDict()


def _lru_put(cache: OrderedDict, key, value, maxsize: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


def invalidate_pack_voice_cache(pack_dir: Path | str | None = None) -> None:
    """Invalidate cached voice counts, discovery results, and WAV durations.

    Pass ``pack_dir=None`` to clear all entries, or a specific workspace directory
    to evict only that skin pack's cache entries.
    """
    with _VOICE_CACHE_LOCK:
        if pack_dir is None:
            _VOICE_COUNT_CACHE.clear()
            _VOICE_DISCOVER_CACHE.clear()
            _WAV_DURATION_CACHE.clear()
            return
        try:
            ws_key = str(Path(pack_dir).resolve())
        except OSError:
            ws_key = str(pack_dir)
        _VOICE_COUNT_CACHE.pop(ws_key, None)
        _VOICE_DISCOVER_CACHE.pop(ws_key, None)
        prefix = ws_key + os.sep
        prefix_cf = prefix.casefold()
        ws_cf = ws_key.casefold()
        stale_wavs = [
            k
            for k in _WAV_DURATION_CACHE
            if k[0].casefold() == ws_cf or k[0].casefold().startswith(prefix_cf)
        ]
        for k in stale_wavs:
            _WAV_DURATION_CACHE.pop(k, None)


def _stat_file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _dir_mtime_ns(path: Path) -> int | None:
    try:
        st = os.stat(path)
        if not stat.S_ISDIR(st.st_mode):
            return None
        return int(st.st_mtime_ns)
    except OSError:
        return None


def _manifest_voice_refs(audio_manifest: dict | None) -> tuple[str, ...]:
    if not isinstance(audio_manifest, dict):
        return ()
    refs: list[str] = []
    seen: set[str] = set()
    for route in audio_manifest.get("routes") or []:
        for variant in route.get("variants") or []:
            rel = str(variant.get("file") or "").replace("\\", "/").lstrip("./")
            if rel and rel.casefold() not in seen:
                seen.add(rel.casefold())
                refs.append(rel)
    refs.sort(key=str.casefold)
    return tuple(refs)


def _manifest_meta_signature(audio_manifest: dict | None) -> str:
    if not isinstance(audio_manifest, dict):
        return ""
    meta_parts: dict = {}
    for key in ("voice_library", "library", "catalog"):
        if key in audio_manifest:
            meta_parts[key] = audio_manifest[key]
    route_meta: list[tuple] = []
    for route in audio_manifest.get("routes") or []:
        for variant in route.get("variants") or []:
            rel = str(variant.get("file") or "").replace("\\", "/").lstrip("./")
            if not rel:
                continue
            route_meta.append(
                (
                    rel,
                    str(variant.get("title") or ""),
                    str(variant.get("label") or ""),
                    str(variant.get("sample_name") or ""),
                    str(variant.get("text") or ""),
                    str(variant.get("subtitle") or ""),
                    str(variant.get("transcript") or ""),
                )
            )
    if route_meta:
        meta_parts["_routes"] = route_meta
    try:
        return json.dumps(meta_parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        return repr(meta_parts)


def _build_voice_snapshot(
    workspace_dir: Path,
    tracked_dirs: tuple[str, ...],
    manifest_refs: tuple[str, ...],
    *,
    include_catalog_files: bool,
    manifest_meta_sig: str = "",
) -> tuple:
    lib_dirs_cf = {d.casefold() for d in VOICE_LIBRARY_DIRS}
    base_dir_mtimes = tuple((d, _dir_mtime_ns(workspace_dir / d)) for d in VOICE_LIBRARY_DIRS)
    extra_dir_mtimes = tuple((d, _dir_mtime_ns(workspace_dir / d)) for d in tracked_dirs)
    manifest_file_sig = _stat_file_sig(workspace_dir / "audio-manifest.json")

    external_refs: list[tuple[str, tuple[int, int] | None]] = []
    for rel in manifest_refs:
        first_part = rel.split("/", 1)[0].casefold()
        if first_part not in lib_dirs_cf:
            external_refs.append((rel, _stat_file_sig(workspace_dir / rel)))

    if not include_catalog_files:
        return (
            base_dir_mtimes,
            extra_dir_mtimes,
            manifest_file_sig,
            manifest_refs,
            tuple(external_refs),
        )

    catalog_sigs: list[tuple[str, tuple[int, int] | None]] = []
    for fname in VOICE_CATALOG_FILES:
        for rel_cand in (fname, f"audio/{fname}", f"voices/{fname}"):
            catalog_sigs.append((rel_cand, _stat_file_sig(workspace_dir / rel_cand)))
    return (
        base_dir_mtimes,
        extra_dir_mtimes,
        manifest_file_sig,
        manifest_refs,
        tuple(external_refs),
        manifest_meta_sig,
        tuple(catalog_sigs),
    )


def _scan_voice_library_wavs(workspace_dir: Path) -> tuple[dict[str, Path], tuple[str, ...]]:
    """Scan standard voice dirs via os.scandir, skipping _normalized, returning (rel->Path, nested_dirs)."""
    found: dict[str, Path] = {}
    nested_dirs: list[str] = []
    lib_root_names = set(VOICE_LIBRARY_DIRS)

    for dirname in VOICE_LIBRARY_DIRS:
        sub = workspace_dir / dirname
        if not sub.is_dir():
            continue
        stack: list[tuple[Path, str]] = [(sub, dirname)]
        while stack:
            cur_dir, cur_rel = stack.pop()
            if cur_rel not in lib_root_names:
                nested_dirs.append(cur_rel)
            try:
                with os.scandir(cur_dir) as it:
                    entries = list(it)
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if name == "_normalized":
                            continue
                        stack.append((Path(entry.path), f"{cur_rel}/{name}"))
                    elif entry.is_file(follow_symlinks=True):
                        if name.casefold().endswith(".wav"):
                            rel = f"{cur_rel}/{name}"
                            found.setdefault(rel, Path(entry.path))
                except OSError:
                    continue

    nested_dirs.sort()
    return found, tuple(nested_dirs)


@dataclass(frozen=True)
class VoiceItem:
    file: str  # workspace-relative POSIX path, e.g. "audio/Hit_React.default-01.wav"
    title: str
    subtitle: str
    duration_sec: float | None
    filename: str
    abs_path: Path


def slot_display_name(logical_slot: str) -> str:
    meta = VOICE_SLOT_META_BY_ID.get(logical_slot)
    return meta.display_name if meta else logical_slot


def slot_description(logical_slot: str) -> str:
    meta = VOICE_SLOT_META_BY_ID.get(logical_slot)
    return meta.description if meta else logical_slot


def _wav_duration_seconds(path: Path) -> float | None:
    try:
        st = os.stat(path)
        cache_key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None
    with _VOICE_CACHE_LOCK:
        if cache_key in _WAV_DURATION_CACHE:
            _WAV_DURATION_CACHE.move_to_end(cache_key)
            return _WAV_DURATION_CACHE[cache_key]
    duration: float | None = None
    try:
        with wave.open(str(path), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0:
                duration = round(frames / float(rate), 2)
    except Exception:
        duration = None
    with _VOICE_CACHE_LOCK:
        _lru_put(_WAV_DURATION_CACHE, cache_key, duration, _WAV_DURATION_CACHE_MAX)
    return duration


def _friendly_title_from_stem(stem: str) -> str:
    """Turn 'Menu.CharacterSelect-01' into '选择角色（菜单） #01' while keeping custom names intact."""
    m = re.match(r"^([A-Za-z0-9_.]+?)-(\d+)$", stem)
    if m:
        base, num = m.group(1), m.group(2)
        if base in VOICE_SLOT_META_BY_ID:
            return f"{VOICE_SLOT_META_BY_ID[base].display_name} #{num}"
    if stem in VOICE_SLOT_META_BY_ID:
        return VOICE_SLOT_META_BY_ID[stem].display_name
    return stem


def _load_optional_catalog_metadata(
    workspace_dir: Path,
    audio_manifest: dict | None,
) -> dict[str, tuple[str, str]]:
    """Read optional friendly titles & subtitles keyed by normalized relative path or filename."""
    meta_map: dict[str, tuple[str, str]] = {}

    def _ingest_entries(raw) -> None:
        if isinstance(raw, dict):
            for k, v in raw.items():
                rel = str(k).replace("\\", "/").lstrip("./")
                if isinstance(v, str):
                    meta_map[rel.casefold()] = (v.strip(), "")
                elif isinstance(v, dict):
                    title = str(v.get("title") or v.get("label") or v.get("name") or "").strip()
                    sub = str(v.get("text") or v.get("subtitle") or v.get("transcript") or "").strip()
                    if title or sub:
                        meta_map[rel.casefold()] = (title, sub)
        elif isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                rel = str(item.get("file") or item.get("path") or "").replace("\\", "/").lstrip("./")
                if not rel:
                    continue
                title = str(
                    item.get("title")
                    or item.get("label")
                    or item.get("name")
                    or item.get("sample_name")
                    or ""
                ).strip()
                sub = str(
                    item.get("text")
                    or item.get("subtitle")
                    or item.get("transcript")
                    or ""
                ).strip()
                if title or sub:
                    meta_map[rel.casefold()] = (title, sub)

    for fname in VOICE_CATALOG_FILES:
        for candidate in (workspace_dir / fname, workspace_dir / "audio" / fname, workspace_dir / "voices" / fname):
            if candidate.is_file():
                try:
                    payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                if isinstance(payload, dict):
                    for key in ("voices", "library", "voice_library", "files", "items"):
                        if key in payload:
                            _ingest_entries(payload[key])
                    if not any(k in payload for k in ("voices", "library", "voice_library", "files", "items")):
                        _ingest_entries(payload)
                elif isinstance(payload, list):
                    _ingest_entries(payload)

    if isinstance(audio_manifest, dict):
        for key in ("voice_library", "library", "catalog"):
            if key in audio_manifest:
                _ingest_entries(audio_manifest[key])
        for route in audio_manifest.get("routes") or []:
            for variant in route.get("variants") or []:
                rel = str(variant.get("file") or "").replace("\\", "/").lstrip("./")
                if not rel or rel.casefold() in meta_map:
                    continue
                title = str(
                    variant.get("title")
                    or variant.get("label")
                    or variant.get("sample_name")
                    or ""
                ).strip()
                sub = str(
                    variant.get("text")
                    or variant.get("subtitle")
                    or variant.get("transcript")
                    or ""
                ).strip()
                if title and title != Path(rel).stem:
                    meta_map[rel.casefold()] = (title, sub)
                elif sub:
                    meta_map[rel.casefold()] = ("", sub)

    return meta_map


def discover_pack_voices(
    workspace_dir: Path,
    audio_manifest: dict | None = None,
) -> list[VoiceItem]:
    """Return every selectable .wav voice file carried by a skin pack workspace."""
    workspace_dir = Path(workspace_dir).resolve()
    ws_key = str(workspace_dir)
    manifest_refs = _manifest_voice_refs(audio_manifest)
    manifest_meta_sig = _manifest_meta_signature(audio_manifest)

    with _VOICE_CACHE_LOCK:
        cached = _VOICE_DISCOVER_CACHE.get(ws_key)
        if cached is not None:
            tracked_dirs, cached_snap, cached_items = cached
            cur_snap = _build_voice_snapshot(
                workspace_dir,
                tracked_dirs,
                manifest_refs,
                include_catalog_files=True,
                manifest_meta_sig=manifest_meta_sig,
            )
            if cur_snap == cached_snap:
                _VOICE_DISCOVER_CACHE.move_to_end(ws_key)
                return list(cached_items)

    found_relatives: dict[str, Path] = {}

    # 1. Include any .wav files referenced in audio-manifest.json
    for rel in manifest_refs:
        p = (workspace_dir / rel).resolve()
        try:
            p.relative_to(workspace_dir)
        except ValueError:
            continue
        if p.is_file() and p.suffix.casefold() == ".wav":
            found_relatives[p.relative_to(workspace_dir).as_posix()] = p

    # 2. Scan all standard voice directories inside the pack (including extra unmapped lines!)
    scanned_wavs, tracked_dirs = _scan_voice_library_wavs(workspace_dir)
    for rel, p in scanned_wavs.items():
        found_relatives.setdefault(rel, p)

    meta_map = _load_optional_catalog_metadata(workspace_dir, audio_manifest)
    items: list[VoiceItem] = []
    for rel in sorted(found_relatives.keys(), key=lambda s: s.casefold()):
        abs_path = found_relatives[rel]
        meta_title, meta_sub = meta_map.get(rel.casefold()) or meta_map.get(
            abs_path.name.casefold(), ("", "")
        )
        title = meta_title or _friendly_title_from_stem(abs_path.stem)
        items.append(
            VoiceItem(
                file=rel,
                title=title,
                subtitle=meta_sub,
                duration_sec=_wav_duration_seconds(abs_path),
                filename=abs_path.name,
                abs_path=abs_path,
            )
        )

    final_snap = _build_voice_snapshot(
        workspace_dir,
        tracked_dirs,
        manifest_refs,
        include_catalog_files=True,
        manifest_meta_sig=manifest_meta_sig,
    )
    items_tuple = tuple(items)
    with _VOICE_CACHE_LOCK:
        _lru_put(
            _VOICE_DISCOVER_CACHE,
            ws_key,
            (tracked_dirs, final_snap, items_tuple),
            _VOICE_CACHE_MAX_PACKS,
        )
    return items


def count_pack_voices(workspace_dir: Path, audio_manifest: dict | None = None) -> int:
    """Fast count of .wav voice files available in a skin pack workspace (mtime-cached)."""
    workspace_dir = Path(workspace_dir).resolve()
    ws_key = str(workspace_dir)
    manifest_refs = _manifest_voice_refs(audio_manifest)

    with _VOICE_CACHE_LOCK:
        cached = _VOICE_COUNT_CACHE.get(ws_key)
        if cached is not None:
            tracked_dirs, cached_snap, cached_count = cached
            cur_snap = _build_voice_snapshot(
                workspace_dir,
                tracked_dirs,
                manifest_refs,
                include_catalog_files=False,
            )
            if cur_snap == cached_snap:
                _VOICE_COUNT_CACHE.move_to_end(ws_key)
                return cached_count

    seen: set[str] = set()
    for rel in manifest_refs:
        if (workspace_dir / rel).is_file():
            seen.add(rel.casefold())

    scanned_wavs, tracked_dirs = _scan_voice_library_wavs(workspace_dir)
    for rel in scanned_wavs:
        seen.add(rel.casefold())

    count = len(seen)
    final_snap = _build_voice_snapshot(
        workspace_dir,
        tracked_dirs,
        manifest_refs,
        include_catalog_files=False,
    )
    with _VOICE_CACHE_LOCK:
        _lru_put(
            _VOICE_COUNT_CACHE,
            ws_key,
            (tracked_dirs, final_snap, count),
            _VOICE_CACHE_MAX_PACKS,
        )
    return count


def ensure_runtime_compatible_wav(
    source_path: Path,
    workspace_dir: Path,
    target_rate: int = 22050,
) -> Path:
    """Ensure a WAV is 22050 Hz mono 16-bit PCM (as required by BazaarSkinManager.Runtime.dll).

    Returns `source_path` untouched if already compliant; otherwise writes a normalized
    copy under `<workspace_dir>/audio/_normalized/` using pure Python stdlib.
    """
    source_path = source_path.resolve()
    with wave.open(str(source_path), "rb") as wf:
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        rate = wf.getframerate()
        nframes = wf.getnframes()
        comptype = wf.getcomptype()
        if comptype != "NONE":
            raise ValueError(f"不支持压缩格式 WAV ({comptype})：{source_path.name}")
        if nch == 1 and sw == 2 and rate == target_rate:
            return source_path
        if sw not in {1, 2}:
            raise ValueError(f"仅支持 8-bit/16-bit PCM WAV：{source_path.name}")
        raw = wf.readframes(nframes)

    # Decode samples into float list [-32768, 32767] and mix down to mono
    if sw == 2:
        total_samples = len(raw) // 2
        unpacked = struct.unpack(f"<{total_samples}h", raw)
    else:
        unpacked = tuple((b - 128) * 256 for b in raw)

    if nch == 1:
        mono = list(unpacked)
    else:
        frame_count = len(unpacked) // nch
        mono = [
            sum(unpacked[i * nch : (i + 1) * nch]) / float(nch)
            for i in range(frame_count)
        ]

    # Linear resample to target_rate if needed
    if rate != target_rate and len(mono) > 1:
        out_len = max(1, round(len(mono) * target_rate / float(rate)))
        ratio = (len(mono) - 1) / float(max(1, out_len - 1))
        resampled: list[int] = []
        last_idx = len(mono) - 1
        for i in range(out_len):
            pos = i * ratio
            idx = int(pos)
            frac = pos - idx
            if idx >= last_idx:
                val = mono[last_idx]
            else:
                val = mono[idx] + (mono[idx + 1] - mono[idx]) * frac
            iv = int(round(val))
            resampled.append(max(-32768, min(32767, iv)))
    else:
        resampled = [max(-32768, min(32767, int(round(v)))) for v in mono]

    norm_dir = workspace_dir / "audio" / "_normalized"
    norm_dir.mkdir(parents=True, exist_ok=True)
    # Stable filename keyed by relative stem
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", source_path.stem).strip("._") or "voice"
    dest = norm_dir / f"{safe_name}_22k_mono.wav"
    packed = struct.pack(f"<{len(resampled)}h", *resampled)
    with wave.open(str(dest), "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(target_rate)
        out_wf.writeframes(packed)
    return dest
