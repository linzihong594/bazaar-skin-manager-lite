using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using BepInEx;
using BepInEx.Bootstrap;
using HarmonyLib;
using Spine.Unity;
using UnityEngine;
using UnityEngine.Profiling;

namespace BazaarSpineTrigger
{
    internal static class GlobalPerfDiagnostics
    {
        private const string ProfilerHarmonyId = "bazaar-skin-lite.global-perf-diagnostics";
        private const float WindowSeconds = 0.5f;
        private const float HitchThresholdMs = 50f;
        private const float SevereHitchThresholdMs = 100f;
        private const float HitchLogCooldownSeconds = 2.0f;
        private const int FrameRingSize = 120;
        private const int MaxPluginRows = 8;
        private const int MaxMethodRows = 10;
        private const int MaxHitchHistory = 4;

        private const int VkF8 = 0x77;
        private const int VkF9 = 0x78;
        private const int VkF10 = 0x79;
        private const int VkF11 = 0x7A;

        private sealed class PluginBucket
        {
            public string Name;
            public long WindowTicks;
            public long LastFrameTicks;
            public long WindowPeakFrameTicks;
            public int WindowCalls;
            public float LastMsPerSec;
            public float LastPeakFrameMs;
            public float LastCallsPerSec;
        }

        private sealed class MethodSlot
        {
            public PluginBucket Bucket;
            public string DisplayName;
            public long WindowTicks;
            public long WindowMaxTicks;
            public long LastFrameTicks;
            public int WindowCalls;
            public float LastMsPerSec;
            public float LastMaxCallMs;
            public int LastCallsPerSec;
        }

        private sealed class HitchRecord
        {
            public string TimeText;
            public float FrameMs;
            public string Summary;
        }

        private static readonly string[] TargetMethodNames =
            new string[] { "Update", "LateUpdate", "FixedUpdate", "OnGUI" };

        private static GlobalPerfDiagnosticsBehaviour _host;
        private static Harmony _profilerHarmony;
        private static bool _deepProfilingEnabled;
        private static bool _hudVisible;
        private static int _patchedMethodCount;
        private static int _discoveredPluginCount;
        private static int _skippedMethodCount;
        private static string _statusMessage = "Press F10 to enable deep per-plugin profiling.";
        private static float _statusUntil;

        private static readonly List<PluginBucket> Buckets = new List<PluginBucket>();
        private static readonly Dictionary<string, PluginBucket> BucketsByName =
            new Dictionary<string, PluginBucket>(StringComparer.OrdinalIgnoreCase);
        private static readonly List<MethodSlot> Slots = new List<MethodSlot>();
        private static readonly Dictionary<IntPtr, MethodSlot> SlotsByHandle =
            new Dictionary<IntPtr, MethodSlot>();

        private static readonly List<PluginBucket> RankedBuckets = new List<PluginBucket>();
        private static readonly List<MethodSlot> RankedMethods = new List<MethodSlot>();
        private static readonly List<HitchRecord> HitchHistory = new List<HitchRecord>();

        private static readonly float[] FrameRing = new float[FrameRingSize];
        private static readonly float[] SortScratch = new float[FrameRingSize];
        private static int _frameRingIdx;
        private static int _frameRingCount;

        private static float _windowAccumSec;
        private static int _windowFrames;
        private static int _windowHitches50;
        private static int _windowHitches100;
        private static float _windowMaxMs;
        private static float _lastHitchLogTime = -10f;

        private static float _metricFps;
        private static float _metricAvgMs;
        private static float _metricP95Ms;
        private static float _metricMaxMs;
        private static int _metricHitches50;
        private static int _metricHitches100;

        private static int _prevGc0;
        private static int _prevGc1;
        private static int _prevGc2;
        private static int _framePrevGc0;
        private static int _framePrevGc1;
        private static int _framePrevGc2;
        private static int _gc0PerSec;
        private static int _gc1PerSec;
        private static int _gc2PerSec;
        private static float _gcMemMb;
        private static float _unityAllocMb;
        private static float _unityReservedMb;

        private static bool _prevF8;
        private static bool _prevF9;
        private static bool _prevF10;
        private static bool _prevF11;
        private static bool _keyApiAvailable = true;

        private static GUIStyle _boxStyle;
        private static GUIStyle _titleStyle;
        private static GUIStyle _labelStyle;
        private static GUIStyle _warnStyle;
        private static GUIStyle _btnStyle;
        private static Texture2D _bgTex;

        private static readonly double TicksToMs = 1000.0 / (double)Stopwatch.Frequency;

        [DllImport("user32.dll")]
        private static extern short GetAsyncKeyState(int vKey);

        internal static bool HudVisible
        {
            get { return _hudVisible; }
        }

        internal static bool DeepProfilingEnabled
        {
            get { return _deepProfilingEnabled; }
        }

        internal static void Initialize(GameObject owner)
        {
            if (owner == null || _host != null)
            {
                return;
            }
            _prevGc0 = GC.CollectionCount(0);
            _prevGc1 = GC.CollectionCount(1);
            _prevGc2 = GC.CollectionCount(2);
            _framePrevGc0 = _prevGc0;
            _framePrevGc1 = _prevGc1;
            _framePrevGc2 = _prevGc2;

            _host = owner.GetComponent<GlobalPerfDiagnosticsBehaviour>();
            if (_host == null)
            {
                _host = owner.AddComponent<GlobalPerfDiagnosticsBehaviour>();
            }
            if (Plugin.Log != null)
            {
                Plugin.Log.LogInfo(
                    "[PerfDiag] Global diagnostics ready. Hotkeys: F8=LivePortrait Toggle, F9=HUD, F10=Deep Plugin Profiler, F11=Dump Log Snapshot.");
            }
        }

        internal static void Shutdown()
        {
            DisableDeepProfiling();
            if (_bgTex != null)
            {
                UnityEngine.Object.Destroy(_bgTex);
                _bgTex = null;
            }
            _boxStyle = null;
            _titleStyle = null;
            _labelStyle = null;
            _warnStyle = null;
            _btnStyle = null;
            if (_host != null)
            {
                UnityEngine.Object.Destroy(_host);
                _host = null;
            }
        }

        internal static void TickFrame()
        {
            PollHotkeys();

            float dtSec = Time.unscaledDeltaTime;
            if (dtSec < 0f || float.IsNaN(dtSec) || float.IsInfinity(dtSec))
            {
                dtSec = 0f;
            }
            else if (dtSec > 2.0f)
            {
                dtSec = 2.0f;
            }
            float dtMs = dtSec * 1000f;

            FrameRing[_frameRingIdx] = dtMs;
            _frameRingIdx = (_frameRingIdx + 1) % FrameRingSize;
            if (_frameRingCount < FrameRingSize)
            {
                _frameRingCount++;
            }

            _windowAccumSec += dtSec;
            _windowFrames++;
            if (dtMs > _windowMaxMs)
            {
                _windowMaxMs = dtMs;
            }
            if (dtMs >= HitchThresholdMs)
            {
                _windowHitches50++;
            }
            if (dtMs >= SevereHitchThresholdMs)
            {
                _windowHitches100++;
            }

            int g0 = GC.CollectionCount(0);
            int g1 = GC.CollectionCount(1);
            int g2 = GC.CollectionCount(2);
            int dg0 = g0 - _framePrevGc0;
            int dg1 = g1 - _framePrevGc1;
            int dg2 = g2 - _framePrevGc2;
            _framePrevGc0 = g0;
            _framePrevGc1 = g1;
            _framePrevGc2 = g2;

            if (_deepProfilingEnabled)
            {
                if (dtMs >= HitchThresholdMs)
                {
                    RecordHitch(dtMs, dg0, dg1, dg2);
                }
                for (int i = 0; i < Buckets.Count; i++)
                {
                    PluginBucket b = Buckets[i];
                    if (b.LastFrameTicks > b.WindowPeakFrameTicks)
                    {
                        b.WindowPeakFrameTicks = b.LastFrameTicks;
                    }
                    b.LastFrameTicks = 0L;
                }
                for (int i = 0; i < Slots.Count; i++)
                {
                    Slots[i].LastFrameTicks = 0L;
                }
            }

            if (_windowAccumSec >= WindowSeconds)
            {
                RefreshWindowStats(_windowAccumSec, g0, g1, g2);
            }
        }

        private static bool IsKeyDownEdge(int vKey, ref bool prevState)
        {
            if (!_keyApiAvailable)
            {
                return false;
            }
            try
            {
                bool down = (GetAsyncKeyState(vKey) & 0x8000) != 0;
                bool edge = down && !prevState;
                prevState = down;
                return edge;
            }
            catch
            {
                _keyApiAvailable = false;
                return false;
            }
        }

        private static void PollHotkeys()
        {
            if (!Application.isFocused)
            {
                _prevF8 = false;
                _prevF9 = false;
                _prevF10 = false;
                _prevF11 = false;
                return;
            }
            if (IsKeyDownEdge(VkF8, ref _prevF8))
            {
                ToggleLivePortraitPause();
            }
            if (IsKeyDownEdge(VkF9, ref _prevF9))
            {
                _hudVisible = !_hudVisible;
            }
            if (IsKeyDownEdge(VkF10, ref _prevF10))
            {
                ToggleDeepProfiling();
            }
            if (IsKeyDownEdge(VkF11, ref _prevF11))
            {
                DumpSnapshotToLog();
            }
        }

        private static void SetStatus(string msg)
        {
            _statusMessage = msg;
            _statusUntil = Time.unscaledTime + 6.0f;
        }

        internal static void ToggleLivePortraitPause()
        {
            bool next = !LiveSpinePortraitDriver.GlobalPauseOverride;
            LiveSpinePortraitDriver.GlobalPauseOverride = next;
            string msg = next
                ? "LiveSpinePortrait PAUSED (F8 to resume)"
                : "LiveSpinePortrait RESUMED (F8 to pause)";
            SetStatus(msg);
            if (Plugin.Log != null)
            {
                Plugin.Log.LogInfo("[PerfDiag] " + msg);
            }
        }

        internal static void ToggleDeepProfiling()
        {
            if (_deepProfilingEnabled)
            {
                DisableDeepProfiling();
                SetStatus("Deep profiler OFF (unpatched cleanly).");
            }
            else
            {
                EnableDeepProfiling();
            }
        }

        private static PluginBucket GetOrCreateBucket(string name)
        {
            string key = string.IsNullOrEmpty(name) ? "UnknownPlugin" : name.Trim();
            PluginBucket bucket;
            if (BucketsByName.TryGetValue(key, out bucket))
            {
                return bucket;
            }
            bucket = new PluginBucket();
            bucket.Name = key;
            BucketsByName[key] = bucket;
            Buckets.Add(bucket);
            return bucket;
        }

        private static bool ShouldSkipAssembly(Assembly asm)
        {
            if (asm == null)
            {
                return true;
            }
            string name = asm.GetName().Name ?? string.Empty;
            if (name.Length == 0)
            {
                return true;
            }
            if (name.StartsWith("System", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("Unity", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("mscorlib", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("netstandard", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("Mono.", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("0Harmony", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("BepInEx", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("HarmonyX", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("spine-", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("DOTween", StringComparison.OrdinalIgnoreCase))
            {
                return true;
            }
            return false;
        }

        private static void EnableDeepProfiling()
        {
            DisableDeepProfiling();
            Buckets.Clear();
            BucketsByName.Clear();
            Slots.Clear();
            SlotsByHandle.Clear();
            RankedBuckets.Clear();
            RankedMethods.Clear();
            HitchHistory.Clear();
            _patchedMethodCount = 0;
            _discoveredPluginCount = 0;
            _skippedMethodCount = 0;

            Dictionary<Assembly, string> targetAssemblies = new Dictionary<Assembly, string>();
            try
            {
                Dictionary<string, PluginInfo> plugins = Chainloader.PluginInfos;
                if (plugins != null)
                {
                    foreach (KeyValuePair<string, PluginInfo> kv in plugins)
                    {
                        PluginInfo info = kv.Value;
                        if (info == null || info.Instance == null)
                        {
                            continue;
                        }
                        Assembly asm = info.Instance.GetType().Assembly;
                        if (ShouldSkipAssembly(asm))
                        {
                            continue;
                        }
                        string dispName = (info.Metadata != null && !string.IsNullOrEmpty(info.Metadata.Name))
                            ? info.Metadata.Name
                            : asm.GetName().Name;
                        if (!targetAssemblies.ContainsKey(asm))
                        {
                            targetAssemblies[asm] = dispName;
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                if (Plugin.Log != null)
                {
                    Plugin.Log.LogWarning("[PerfDiag] Chainloader plugin scan failed: " + ex.Message);
                }
            }

            // Also capture helper assemblies placed under BepInEx/plugins
            try
            {
                string pluginRoot = Paths.PluginPath;
                if (!string.IsNullOrEmpty(pluginRoot))
                {
                    string normRoot = Path.GetFullPath(pluginRoot).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                        + Path.DirectorySeparatorChar;
                    Assembly[] loaded = AppDomain.CurrentDomain.GetAssemblies();
                    for (int i = 0; i < loaded.Length; i++)
                    {
                        Assembly asm = loaded[i];
                        if (ShouldSkipAssembly(asm) || targetAssemblies.ContainsKey(asm))
                        {
                            continue;
                        }
                        string loc = null;
                        try
                        {
                            if (!asm.IsDynamic)
                            {
                                loc = asm.Location;
                            }
                        }
                        catch
                        {
                            loc = null;
                        }
                        if (string.IsNullOrEmpty(loc))
                        {
                            continue;
                        }
                        string fullLoc;
                        try
                        {
                            fullLoc = Path.GetFullPath(loc);
                        }
                        catch
                        {
                            continue;
                        }
                        if (fullLoc.StartsWith(normRoot, StringComparison.OrdinalIgnoreCase))
                        {
                            targetAssemblies[asm] = asm.GetName().Name;
                        }
                    }
                }
            }
            catch
            {
            }

            _discoveredPluginCount = targetAssemblies.Count;
            _profilerHarmony = new Harmony(ProfilerHarmonyId);
            HarmonyMethod prefix = new HarmonyMethod(
                typeof(GlobalPerfDiagnostics).GetMethod("HookPrefix", BindingFlags.Static | BindingFlags.NonPublic));
            HarmonyMethod postfix = new HarmonyMethod(
                typeof(GlobalPerfDiagnostics).GetMethod("HookPostfix", BindingFlags.Static | BindingFlags.NonPublic));

            Type monoBehType = typeof(MonoBehaviour);
            const BindingFlags flags =
                BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly;

            foreach (KeyValuePair<Assembly, string> kv in targetAssemblies)
            {
                Assembly asm = kv.Key;
                string pluginName = kv.Value;
                PluginBucket bucket = GetOrCreateBucket(pluginName);

                Type[] types;
                try
                {
                    types = asm.GetTypes();
                }
                catch (ReflectionTypeLoadException rtle)
                {
                    types = rtle.Types;
                }
                catch
                {
                    continue;
                }
                if (types == null)
                {
                    continue;
                }

                for (int tIdx = 0; tIdx < types.Length; tIdx++)
                {
                    Type type = types[tIdx];
                    if (type == null || type.IsAbstract || type.IsGenericTypeDefinition || type.ContainsGenericParameters)
                    {
                        continue;
                    }
                    if (!monoBehType.IsAssignableFrom(type))
                    {
                        continue;
                    }
                    // Strictly skip self/diagnostic types to prevent recursion
                    if (type == typeof(Plugin) || type == typeof(GlobalPerfDiagnosticsBehaviour))
                    {
                        continue;
                    }

                    for (int mIdx = 0; mIdx < TargetMethodNames.Length; mIdx++)
                    {
                        MethodInfo mi = null;
                        try
                        {
                            mi = type.GetMethod(TargetMethodNames[mIdx], flags, null, Type.EmptyTypes, null);
                        }
                        catch
                        {
                            continue;
                        }
                        if (mi == null || mi.IsAbstract || mi.IsGenericMethodDefinition || mi.ContainsGenericParameters)
                        {
                            continue;
                        }
                        if (mi.GetMethodBody() == null)
                        {
                            continue;
                        }
                        IntPtr handle = mi.MethodHandle.Value;
                        if (SlotsByHandle.ContainsKey(handle))
                        {
                            continue;
                        }
                        try
                        {
                            _profilerHarmony.Patch(mi, prefix: prefix, postfix: postfix);
                            MethodSlot slot = new MethodSlot();
                            slot.Bucket = bucket;
                            slot.DisplayName = pluginName + " :: " + type.Name + "." + mi.Name;
                            SlotsByHandle[handle] = slot;
                            Slots.Add(slot);
                            _patchedMethodCount++;
                        }
                        catch
                        {
                            _skippedMethodCount++;
                        }
                    }
                }
            }

            _deepProfilingEnabled = true;
            _windowAccumSec = 0f;
            _windowFrames = 0;
            string status = string.Format(
                CultureInfo.InvariantCulture,
                "Deep hook ON: {0} plugin asm(s), {1} method(s) (skip {2}).",
                _discoveredPluginCount,
                _patchedMethodCount,
                _skippedMethodCount);
            SetStatus(status);
            if (Plugin.Log != null)
            {
                Plugin.Log.LogInfo("[PerfDiag] " + status);
            }
        }

        private static void DisableDeepProfiling()
        {
            _deepProfilingEnabled = false;
            if (_profilerHarmony != null)
            {
                try
                {
                    _profilerHarmony.UnpatchSelf();
                }
                catch
                {
                }
                _profilerHarmony = null;
            }
            SlotsByHandle.Clear();
            Slots.Clear();
            _patchedMethodCount = 0;
        }

        private static void HookPrefix(out long __state)
        {
            __state = Stopwatch.GetTimestamp();
        }

        private static void HookPostfix(MethodBase __originalMethod, long __state)
        {
            if (!_deepProfilingEnabled || __originalMethod == null || __state == 0L)
            {
                return;
            }
            long elapsed = Stopwatch.GetTimestamp() - __state;
            if (elapsed <= 0L)
            {
                return;
            }
            MethodSlot slot;
            if (!SlotsByHandle.TryGetValue(__originalMethod.MethodHandle.Value, out slot))
            {
                return;
            }
            slot.WindowTicks += elapsed;
            slot.LastFrameTicks += elapsed;
            if (elapsed > slot.WindowMaxTicks)
            {
                slot.WindowMaxTicks = elapsed;
            }
            slot.WindowCalls++;

            PluginBucket b = slot.Bucket;
            b.WindowTicks += elapsed;
            b.LastFrameTicks += elapsed;
            b.WindowCalls++;
        }

        private static void RecordHitch(float frameMs, int dg0, int dg1, int dg2)
        {
            PluginBucket topBucket = null;
            long topBucketTicks = 0L;
            for (int i = 0; i < Buckets.Count; i++)
            {
                PluginBucket b = Buckets[i];
                if (b.LastFrameTicks > topBucketTicks)
                {
                    topBucketTicks = b.LastFrameTicks;
                    topBucket = b;
                }
            }
            MethodSlot topMethod = null;
            long topMethodTicks = 0L;
            for (int i = 0; i < Slots.Count; i++)
            {
                MethodSlot s = Slots[i];
                if (s.LastFrameTicks > topMethodTicks)
                {
                    topMethodTicks = s.LastFrameTicks;
                    topMethod = s;
                }
            }

            string summary;
            if (topMethod != null && topMethodTicks > 0L)
            {
                summary = string.Format(
                    CultureInfo.InvariantCulture,
                    "{0} ({1:F1}ms) | GC +{2}/{3}/{4}",
                    topMethod.DisplayName,
                    topMethodTicks * TicksToMs,
                    dg0,
                    dg1,
                    dg2);
            }
            else if (topBucket != null && topBucketTicks > 0L)
            {
                summary = string.Format(
                    CultureInfo.InvariantCulture,
                    "{0} ({1:F1}ms) | GC +{2}/{3}/{4}",
                    topBucket.Name,
                    topBucketTicks * TicksToMs,
                    dg0,
                    dg1,
                    dg2);
            }
            else
            {
                summary = string.Format(
                    CultureInfo.InvariantCulture,
                    "Engine/GPU/Native (LivePort {0:F2}ms) | GC +{1}/{2}/{3}",
                    LiveSpinePortraitDriver.LastStepMs,
                    dg0,
                    dg1,
                    dg2);
            }

            HitchRecord rec = new HitchRecord();
            rec.TimeText = DateTime.Now.ToString("HH:mm:ss", CultureInfo.InvariantCulture);
            rec.FrameMs = frameMs;
            rec.Summary = summary;
            HitchHistory.Insert(0, rec);
            while (HitchHistory.Count > MaxHitchHistory)
            {
                HitchHistory.RemoveAt(HitchHistory.Count - 1);
            }

            float now = Time.unscaledTime;
            if (Plugin.Log != null && now - _lastHitchLogTime >= HitchLogCooldownSeconds)
            {
                _lastHitchLogTime = now;
                Plugin.Log.LogWarning(string.Format(
                    CultureInfo.InvariantCulture,
                    "[PerfDiag] HITCH {0:F1}ms -> {1}",
                    frameMs,
                    summary));
            }
        }

        private static int CompareBucketsDesc(PluginBucket a, PluginBucket b)
        {
            return b.LastMsPerSec.CompareTo(a.LastMsPerSec);
        }

        private static int CompareMethodsDesc(MethodSlot a, MethodSlot b)
        {
            return b.LastMsPerSec.CompareTo(a.LastMsPerSec);
        }

        private static void RefreshWindowStats(float winSec, int g0, int g1, int g2)
        {
            if (winSec <= 0.001f)
            {
                winSec = WindowSeconds;
            }
            _metricFps = _windowFrames / winSec;
            _metricAvgMs = _windowFrames > 0 ? (winSec * 1000f / _windowFrames) : 0f;
            _metricMaxMs = _windowMaxMs;
            _metricHitches50 = _windowHitches50;
            _metricHitches100 = _windowHitches100;

            if (_frameRingCount > 0)
            {
                for (int i = 0; i < _frameRingCount; i++)
                {
                    SortScratch[i] = FrameRing[i];
                }
                Array.Sort(SortScratch, 0, _frameRingCount);
                int p95Idx = (int)((_frameRingCount - 1) * 0.95f);
                if (p95Idx < 0) p95Idx = 0;
                if (p95Idx >= _frameRingCount) p95Idx = _frameRingCount - 1;
                _metricP95Ms = SortScratch[p95Idx];
            }

            _gc0PerSec = (int)Math.Round((g0 - _prevGc0) / winSec);
            _gc1PerSec = (int)Math.Round((g1 - _prevGc1) / winSec);
            _gc2PerSec = (int)Math.Round((g2 - _prevGc2) / winSec);
            _prevGc0 = g0;
            _prevGc1 = g1;
            _prevGc2 = g2;

            _gcMemMb = GC.GetTotalMemory(false) / (1024f * 1024f);
            try
            {
                _unityAllocMb = Profiler.GetTotalAllocatedMemoryLong() / (1024f * 1024f);
                _unityReservedMb = Profiler.GetTotalReservedMemoryLong() / (1024f * 1024f);
            }
            catch
            {
                _unityAllocMb = 0f;
                _unityReservedMb = 0f;
            }

            if (_deepProfilingEnabled)
            {
                RankedBuckets.Clear();
                for (int i = 0; i < Buckets.Count; i++)
                {
                    PluginBucket b = Buckets[i];
                    b.LastMsPerSec = (float)((b.WindowTicks * TicksToMs) / winSec);
                    b.LastPeakFrameMs = (float)(b.WindowPeakFrameTicks * TicksToMs);
                    b.LastCallsPerSec = b.WindowCalls / winSec;
                    b.WindowTicks = 0L;
                    b.WindowPeakFrameTicks = 0L;
                    b.WindowCalls = 0;
                    if (b.LastCallsPerSec > 0f || b.LastMsPerSec > 0f)
                    {
                        RankedBuckets.Add(b);
                    }
                }
                RankedBuckets.Sort(CompareBucketsDesc);

                RankedMethods.Clear();
                for (int i = 0; i < Slots.Count; i++)
                {
                    MethodSlot s = Slots[i];
                    s.LastMsPerSec = (float)((s.WindowTicks * TicksToMs) / winSec);
                    s.LastMaxCallMs = (float)(s.WindowMaxTicks * TicksToMs);
                    s.LastCallsPerSec = (int)Math.Round(s.WindowCalls / winSec);
                    s.WindowTicks = 0L;
                    s.WindowMaxTicks = 0L;
                    s.WindowCalls = 0;
                    if (s.LastCallsPerSec > 0 || s.LastMsPerSec > 0f)
                    {
                        RankedMethods.Add(s);
                    }
                }
                RankedMethods.Sort(CompareMethodsDesc);
            }

            _windowAccumSec = 0f;
            _windowFrames = 0;
            _windowMaxMs = 0f;
            _windowHitches50 = 0;
            _windowHitches100 = 0;
        }

        private static int CountAllOfType(Type t)
        {
            try
            {
                UnityEngine.Object[] arr = Resources.FindObjectsOfTypeAll(t);
                return arr != null ? arr.Length : 0;
            }
            catch
            {
                return -1;
            }
        }

        internal static void DumpSnapshotToLog()
        {
            if (Plugin.Log == null)
            {
                return;
            }
            StringBuilder sb = new StringBuilder(2048);
            sb.AppendLine("[PerfDiag] ===== GLOBAL PERFORMANCE SNAPSHOT =====");
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "FPS={0:F1} Avg={1:F1}ms P95={2:F1}ms Max={3:F1}ms Hitch50={4} Hitch100={5}\n",
                _metricFps,
                _metricAvgMs,
                _metricP95Ms,
                _metricMaxMs,
                _metricHitches50,
                _metricHitches100);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "Memory: GC={0:F1}MB UnityAlloc={1:F1}MB UnityReserved={2:F1}MB GC/s={3}/{4}/{5} GCTotal={6}/{7}/{8}\n",
                _gcMemMb,
                _unityAllocMb,
                _unityReservedMb,
                _gc0PerSec,
                _gc1PerSec,
                _gc2PerSec,
                _prevGc0,
                _prevGc1,
                _prevGc2);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "LiveSpinePortrait: drivers={0} paused={1} last={2:F2}ms avg={3:F2}ms\n",
                LiveSpinePortraitDriver.ActiveDrivers.Count,
                LiveSpinePortraitDriver.GlobalPauseOverride,
                LiveSpinePortraitDriver.LastStepMs,
                LiveSpinePortraitDriver.AvgStepMs);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "UnityObjects: GameObject={0} Texture2D={1} RenderTexture={2} Mesh={3} AudioClip={4} SkeletonAnimation={5}\n",
                CountAllOfType(typeof(GameObject)),
                CountAllOfType(typeof(Texture2D)),
                CountAllOfType(typeof(RenderTexture)),
                CountAllOfType(typeof(Mesh)),
                CountAllOfType(AccessTools.TypeByName("UnityEngine.AudioClip")),
                CountAllOfType(typeof(SkeletonAnimation)));

            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "DeepProfiler={0} plugins={1} patchedMethods={2} skipped={3}\n",
                _deepProfilingEnabled,
                _discoveredPluginCount,
                _patchedMethodCount,
                _skippedMethodCount);

            if (RankedBuckets.Count > 0)
            {
                sb.AppendLine("--- Plugin CPU Ranking (ms/sec) ---");
                for (int i = 0; i < RankedBuckets.Count; i++)
                {
                    PluginBucket b = RankedBuckets[i];
                    sb.AppendFormat(
                        CultureInfo.InvariantCulture,
                        "  #{0} {1}: {2:F2} ms/s | peak={3:F2} ms | calls/s={4:F0}\n",
                        i + 1,
                        b.Name,
                        b.LastMsPerSec,
                        b.LastPeakFrameMs,
                        b.LastCallsPerSec);
                }
            }
            if (RankedMethods.Count > 0)
            {
                sb.AppendLine("--- Top 15 Methods (ms/sec) ---");
                int limit = Math.Min(15, RankedMethods.Count);
                for (int i = 0; i < limit; i++)
                {
                    MethodSlot m = RankedMethods[i];
                    sb.AppendFormat(
                        CultureInfo.InvariantCulture,
                        "  #{0} {1}: {2:F2} ms/s | max={3:F2} ms | calls/s={4}\n",
                        i + 1,
                        m.DisplayName,
                        m.LastMsPerSec,
                        m.LastMaxCallMs,
                        m.LastCallsPerSec);
                }
            }
            if (HitchHistory.Count > 0)
            {
                sb.AppendLine("--- Recent Hitches (>=50ms) ---");
                for (int i = 0; i < HitchHistory.Count; i++)
                {
                    HitchRecord h = HitchHistory[i];
                    sb.AppendFormat(
                        CultureInfo.InvariantCulture,
                        "  [{0}] {1:F1}ms -> {2}\n",
                        h.TimeText,
                        h.FrameMs,
                        h.Summary);
                }
            }
            sb.AppendLine("[PerfDiag] ===== END SNAPSHOT =====");
            Plugin.Log.LogInfo(sb.ToString());
            SetStatus("Snapshot dumped to BepInEx\\LogOutput.log (export diagnostics to share).");
        }

        private static void EnsureStyles()
        {
            if (_boxStyle != null)
            {
                return;
            }
            _bgTex = new Texture2D(1, 1, TextureFormat.RGBA32, false);
            _bgTex.SetPixel(0, 0, new Color(0.06f, 0.08f, 0.12f, 0.88f));
            _bgTex.Apply();

            _boxStyle = new GUIStyle(GUI.skin.box);
            _boxStyle.normal.background = _bgTex;
            _boxStyle.padding = new RectOffset(10, 10, 8, 8);

            _titleStyle = new GUIStyle(GUI.skin.label);
            _titleStyle.fontSize = 13;
            _titleStyle.fontStyle = FontStyle.Bold;
            _titleStyle.normal.textColor = new Color(0.45f, 0.85f, 1.0f, 1.0f);

            _labelStyle = new GUIStyle(GUI.skin.label);
            _labelStyle.fontSize = 12;
            _labelStyle.normal.textColor = new Color(0.92f, 0.94f, 0.97f, 1.0f);
            _labelStyle.wordWrap = false;

            _warnStyle = new GUIStyle(GUI.skin.label);
            _warnStyle.fontSize = 12;
            _warnStyle.normal.textColor = new Color(1.0f, 0.72f, 0.30f, 1.0f);
            _warnStyle.wordWrap = false;

            _btnStyle = new GUIStyle(GUI.skin.button);
            _btnStyle.fontSize = 11;
        }

        internal static void DrawHud()
        {
            if (!_hudVisible)
            {
                return;
            }
            EnsureStyles();

            float width = 540f;
            float x = Math.Max(10f, Screen.width - width - 12f);
            float y = 12f;

            GUILayout.BeginArea(new Rect(x, y, width, Screen.height - 24f), _boxStyle);
            GUILayout.Label(
                "Bazaar Global Perf Diagnostics  (F9 Hide | F10 Hook | F8 Portrait | F11 Log)",
                _titleStyle);

            GUILayout.BeginHorizontal();
            if (GUILayout.Button(
                _deepProfilingEnabled ? "[F10] Deep Hook: ON" : "[F10] Deep Hook: OFF",
                _btnStyle,
                GUILayout.Height(22f)))
            {
                ToggleDeepProfiling();
            }
            if (GUILayout.Button(
                LiveSpinePortraitDriver.GlobalPauseOverride ? "[F8] LivePortrait: PAUSED" : "[F8] LivePortrait: ON",
                _btnStyle,
                GUILayout.Height(22f)))
            {
                ToggleLivePortraitPause();
            }
            if (GUILayout.Button("[F11] Dump Log", _btnStyle, GUILayout.Height(22f)))
            {
                DumpSnapshotToLog();
            }
            if (GUILayout.Button("[F9] Hide", _btnStyle, GUILayout.Height(22f), GUILayout.Width(68f)))
            {
                _hudVisible = false;
            }
            GUILayout.EndHorizontal();

            GUIStyle fpsStyle = (_metricP95Ms >= 35f || _metricMaxMs >= HitchThresholdMs) ? _warnStyle : _labelStyle;
            GUILayout.Label(string.Format(
                CultureInfo.InvariantCulture,
                "FPS: {0:F1}  Avg: {1:F1}ms  P95: {2:F1}ms  Max: {3:F1}ms  Hitch(>50/>100): {4}/{5}",
                _metricFps,
                _metricAvgMs,
                _metricP95Ms,
                _metricMaxMs,
                _metricHitches50,
                _metricHitches100), fpsStyle);

            GUILayout.Label(string.Format(
                CultureInfo.InvariantCulture,
                "Mem: GC {0:F0}MB | Unity {1:F0}/{2:F0}MB | GC/s: {3}/{4}/{5} (Total {6}/{7}/{8})",
                _gcMemMb,
                _unityAllocMb,
                _unityReservedMb,
                _gc0PerSec,
                _gc1PerSec,
                _gc2PerSec,
                _prevGc0,
                _prevGc1,
                _prevGc2), _labelStyle);

            GUILayout.Label(string.Format(
                CultureInfo.InvariantCulture,
                "LiveSpinePortrait: drivers={0} state={1} last={2:F2}ms avg={3:F2}ms",
                LiveSpinePortraitDriver.ActiveDrivers.Count,
                LiveSpinePortraitDriver.GlobalPauseOverride ? "PAUSED" : "ON",
                LiveSpinePortraitDriver.LastStepMs,
                LiveSpinePortraitDriver.AvgStepMs), _labelStyle);

            if (_deepProfilingEnabled)
            {
                GUILayout.Space(4f);
                GUILayout.Label(
                    string.Format(
                        CultureInfo.InvariantCulture,
                        "Plugin CPU Ranking ({0} patched methods):",
                        _patchedMethodCount),
                    _titleStyle);
                int bLimit = Math.Min(MaxPluginRows, RankedBuckets.Count);
                for (int i = 0; i < bLimit; i++)
                {
                    PluginBucket b = RankedBuckets[i];
                    GUIStyle rowStyle = (b.LastMsPerSec >= 30f || b.LastPeakFrameMs >= 20f) ? _warnStyle : _labelStyle;
                    GUILayout.Label(string.Format(
                        CultureInfo.InvariantCulture,
                        " {0}. {1}: {2:F2} ms/s | peak {3:F2} ms | {4:F0} calls/s",
                        i + 1,
                        b.Name,
                        b.LastMsPerSec,
                        b.LastPeakFrameMs,
                        b.LastCallsPerSec), rowStyle);
                }

                GUILayout.Space(4f);
                GUILayout.Label("Top Methods (ms/s):", _titleStyle);
                int mLimit = Math.Min(MaxMethodRows, RankedMethods.Count);
                for (int i = 0; i < mLimit; i++)
                {
                    MethodSlot m = RankedMethods[i];
                    GUIStyle mStyle = (m.LastMsPerSec >= 20f || m.LastMaxCallMs >= 15f) ? _warnStyle : _labelStyle;
                    GUILayout.Label(string.Format(
                        CultureInfo.InvariantCulture,
                        " {0}. {1}: {2:F2} ms/s (max {3:F2} ms)",
                        i + 1,
                        m.DisplayName,
                        m.LastMsPerSec,
                        m.LastMaxCallMs), mStyle);
                }
            }

            if (HitchHistory.Count > 0)
            {
                GUILayout.Space(4f);
                GUILayout.Label("Recent Hitches (>=50ms):", _titleStyle);
                for (int i = 0; i < HitchHistory.Count; i++)
                {
                    HitchRecord h = HitchHistory[i];
                    GUILayout.Label(string.Format(
                        CultureInfo.InvariantCulture,
                        " [{0}] {1:F0}ms -> {2}",
                        h.TimeText,
                        h.FrameMs,
                        h.Summary), _warnStyle);
                }
            }

            if (!string.IsNullOrEmpty(_statusMessage) && Time.unscaledTime <= _statusUntil)
            {
                GUILayout.Space(4f);
                GUILayout.Label(_statusMessage, _titleStyle);
            }

            GUILayout.EndArea();
        }
    }

    internal sealed class GlobalPerfDiagnosticsBehaviour : MonoBehaviour
    {
        private void Update()
        {
            GlobalPerfDiagnostics.TickFrame();
        }

        private void OnGUI()
        {
            GlobalPerfDiagnostics.DrawHud();
        }
    }
}
