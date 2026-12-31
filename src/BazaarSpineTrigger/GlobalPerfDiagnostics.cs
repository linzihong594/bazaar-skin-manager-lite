using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text;
using BepInEx;
using BepInEx.Bootstrap;
using HarmonyLib;
using Spine.Unity;
using UnityEngine;
using UnityEngine.Profiling;
using UnityEngine.SceneManagement;

namespace BazaarSpineTrigger
{
    internal static class GlobalPerfDiagnostics
    {
        private const string ProfilerHarmonyId = "bazaar-skin-lite.global-perf-diagnostics";
        private const float AutoStartDelaySeconds = 5.0f;
        private const float PeriodicReportIntervalSeconds = 60.0f;
        private const float SceneReportCooldownSeconds = 20.0f;
        private const float HitchThreshold50Ms = 50f;
        private const float HitchThreshold80Ms = 80f;
        private const float HitchThreshold200Ms = 200f;
        private const float HitchLogCooldownSeconds = 3.0f;
        private const int MaxHitchLogsPerSession = 120;
        private const int FrameRingSize = 120;
        private const int MaxTopMethods = 12;

        private sealed class PluginBucket
        {
            public string Name;
            public long IntervalTicks;
            public long TotalTicks;
            public long LastFrameTicks;
            public long IntervalPeakFrameTicks;
            public int IntervalCalls;
            public float LastMsPerSec;
            public float LastPeakFrameMs;
            public float LastCallsPerSec;
        }

        private sealed class MethodSlot
        {
            public PluginBucket Bucket;
            public string DisplayName;
            public long IntervalTicks;
            public long IntervalMaxCallTicks;
            public long LastFrameTicks;
            public int IntervalCalls;
            public float LastMsPerSec;
            public float LastMaxCallMs;
            public int LastCallsPerSec;
        }

        private static readonly string[] TargetMethodNames =
            new string[] { "Update", "LateUpdate", "FixedUpdate", "OnGUI" };

        private static GlobalPerfDiagnosticsBehaviour _host;
        private static Harmony _profilerHarmony;
        private static bool _autoStartPending;
        private static float _autoStartAt;
        private static bool _deepProfilingEnabled;
        private static int _patchedMethodCount;
        private static int _discoveredPluginCount;
        private static int _skippedMethodCount;
        private static int _hitchLogCount;
        private static string _activeSceneName = "unknown";

        private static readonly List<PluginBucket> Buckets = new List<PluginBucket>();
        private static readonly Dictionary<string, PluginBucket> BucketsByName =
            new Dictionary<string, PluginBucket>(StringComparer.OrdinalIgnoreCase);
        private static readonly List<MethodSlot> Slots = new List<MethodSlot>();
        private static readonly Dictionary<IntPtr, MethodSlot> SlotsByHandle =
            new Dictionary<IntPtr, MethodSlot>();

        private static readonly List<PluginBucket> RankedBuckets = new List<PluginBucket>();
        private static readonly List<PluginBucket> HitchBuckets = new List<PluginBucket>();
        private static readonly List<MethodSlot> RankedMethods = new List<MethodSlot>();

        private static readonly float[] FrameRing = new float[FrameRingSize];
        private static readonly float[] SortScratch = new float[FrameRingSize];
        private static int _frameRingIdx;
        private static int _frameRingCount;

        private static float _intervalAccumSec;
        private static int _intervalFrames;
        private static int _intervalHitches50;
        private static int _intervalHitches80;
        private static int _intervalHitches200;
        private static int _totalHitches50;
        private static int _totalHitches80;
        private static int _totalHitches200;
        private static float _intervalMaxMs;
        private static float _lastHitchLogTime = -10f;
        private static float _lastSceneReportTime = -30f;

        private static int _intervalStartGc0;
        private static int _intervalStartGc1;
        private static int _intervalStartGc2;
        private static int _framePrevGc0;
        private static int _framePrevGc1;
        private static int _framePrevGc2;

        private static readonly double TicksToMs = 1000.0 / (double)Stopwatch.Frequency;

        internal static void Initialize(GameObject owner)
        {
            SyncWithConfig(owner);
        }

        internal static void SyncWithConfig(GameObject owner)
        {
            if (!TriggerConfig.PerfDiagEnabled)
            {
                if (_host != null || _deepProfilingEnabled || _autoStartPending)
                {
                    Shutdown();
                }
                return;
            }
            if (owner == null || _host != null)
            {
                return;
            }
            int g0 = GC.CollectionCount(0);
            int g1 = GC.CollectionCount(1);
            int g2 = GC.CollectionCount(2);
            _intervalStartGc0 = g0;
            _intervalStartGc1 = g1;
            _intervalStartGc2 = g2;
            _framePrevGc0 = g0;
            _framePrevGc1 = g1;
            _framePrevGc2 = g2;
            _autoStartPending = true;
            _autoStartAt = Time.unscaledTime + AutoStartDelaySeconds;
            try
            {
                Scene active = SceneManager.GetActiveScene();
                if (!string.IsNullOrEmpty(active.name))
                {
                    _activeSceneName = active.name;
                }
            }
            catch
            {
            }

            _host = owner.GetComponent<GlobalPerfDiagnosticsBehaviour>();
            if (_host == null)
            {
                _host = owner.AddComponent<GlobalPerfDiagnosticsBehaviour>();
            }
            if (Plugin.Log != null)
            {
                Plugin.Log.LogInfo(
                    "[PerfDiag] Silent background profiler scheduled (enabled via @perf_diag=1, starts in 5s).");
            }
        }

        internal static void OnSceneLoaded(string sceneName)
        {
            if (!string.IsNullOrEmpty(sceneName))
            {
                _activeSceneName = sceneName;
            }
            if (!_deepProfilingEnabled)
            {
                return;
            }
            float now = Time.unscaledTime;
            if (now - _lastSceneReportTime >= SceneReportCooldownSeconds)
            {
                _lastSceneReportTime = now;
                LogReport("SCENE:" + _activeSceneName, true);
            }
        }

        internal static void Shutdown()
        {
            if (_deepProfilingEnabled || _intervalFrames > 0)
            {
                try
                {
                    LogReport("SHUTDOWN", true);
                }
                catch
                {
                }
            }
            _autoStartPending = false;
            DisableDeepProfiling();
            if (_host != null)
            {
                UnityEngine.Object.Destroy(_host);
                _host = null;
            }
        }

        internal static void TickFrame()
        {
            float now = Time.unscaledTime;
            if (_autoStartPending && now >= _autoStartAt)
            {
                _autoStartPending = false;
                EnableDeepProfiling();
            }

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

            _intervalAccumSec += dtSec;
            _intervalFrames++;
            if (dtMs > _intervalMaxMs)
            {
                _intervalMaxMs = dtMs;
            }
            if (dtMs >= HitchThreshold50Ms)
            {
                _intervalHitches50++;
                _totalHitches50++;
            }
            if (dtMs >= HitchThreshold80Ms)
            {
                _intervalHitches80++;
                _totalHitches80++;
            }
            if (dtMs >= HitchThreshold200Ms)
            {
                _intervalHitches200++;
                _totalHitches200++;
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
                if (dtMs >= HitchThreshold80Ms &&
                    _hitchLogCount < MaxHitchLogsPerSession &&
                    now - _lastHitchLogTime >= HitchLogCooldownSeconds)
                {
                    _lastHitchLogTime = now;
                    _hitchLogCount++;
                    LogHitch(dtMs, dg0, dg1, dg2);
                }

                for (int i = 0; i < Buckets.Count; i++)
                {
                    PluginBucket b = Buckets[i];
                    if (b.LastFrameTicks > b.IntervalPeakFrameTicks)
                    {
                        b.IntervalPeakFrameTicks = b.LastFrameTicks;
                    }
                    b.LastFrameTicks = 0L;
                }
                for (int i = 0; i < Slots.Count; i++)
                {
                    Slots[i].LastFrameTicks = 0L;
                }
            }

            if (_intervalAccumSec >= PeriodicReportIntervalSeconds)
            {
                LogReport("PERIODIC SUMMARY", false);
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
            HitchBuckets.Clear();
            RankedMethods.Clear();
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

            try
            {
                string pluginRoot = Paths.PluginPath;
                if (!string.IsNullOrEmpty(pluginRoot))
                {
                    string normRoot = Path.GetFullPath(pluginRoot).TrimEnd(
                        Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar) +
                        Path.DirectorySeparatorChar;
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
            _intervalAccumSec = 0f;
            _intervalFrames = 0;
            _intervalMaxMs = 0f;
            _intervalHitches50 = 0;
            _intervalHitches80 = 0;
            _intervalHitches200 = 0;
            _intervalStartGc0 = GC.CollectionCount(0);
            _intervalStartGc1 = GC.CollectionCount(1);
            _intervalStartGc2 = GC.CollectionCount(2);

            if (Plugin.Log != null)
            {
                Plugin.Log.LogInfo(string.Format(
                    CultureInfo.InvariantCulture,
                    "[PerfDiag] Background profiler active: {0} plugin asm(s), {1} method(s) patched (skip {2}).",
                    _discoveredPluginCount,
                    _patchedMethodCount,
                    _skippedMethodCount));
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
            slot.IntervalTicks += elapsed;
            slot.LastFrameTicks += elapsed;
            if (elapsed > slot.IntervalMaxCallTicks)
            {
                slot.IntervalMaxCallTicks = elapsed;
            }
            slot.IntervalCalls++;

            PluginBucket b = slot.Bucket;
            b.IntervalTicks += elapsed;
            b.TotalTicks += elapsed;
            b.LastFrameTicks += elapsed;
            b.IntervalCalls++;
        }

        private static int CompareBucketsByLastFrameDesc(PluginBucket a, PluginBucket b)
        {
            return b.LastFrameTicks.CompareTo(a.LastFrameTicks);
        }

        private static int CompareBucketsDesc(PluginBucket a, PluginBucket b)
        {
            return b.LastMsPerSec.CompareTo(a.LastMsPerSec);
        }

        private static int CompareMethodsDesc(MethodSlot a, MethodSlot b)
        {
            return b.LastMsPerSec.CompareTo(a.LastMsPerSec);
        }

        private static void LogHitch(float frameMs, int dg0, int dg1, int dg2)
        {
            if (Plugin.Log == null)
            {
                return;
            }
            HitchBuckets.Clear();
            for (int i = 0; i < Buckets.Count; i++)
            {
                if (Buckets[i].LastFrameTicks > 0L)
                {
                    HitchBuckets.Add(Buckets[i]);
                }
            }
            HitchBuckets.Sort(CompareBucketsByLastFrameDesc);

            StringBuilder topPlugins = new StringBuilder(128);
            int pLimit = Math.Min(3, HitchBuckets.Count);
            for (int i = 0; i < pLimit; i++)
            {
                if (i > 0)
                {
                    topPlugins.Append(", ");
                }
                topPlugins.AppendFormat(
                    CultureInfo.InvariantCulture,
                    "{0}={1:F1}ms",
                    HitchBuckets[i].Name,
                    HitchBuckets[i].LastFrameTicks * TicksToMs);
            }
            if (topPlugins.Length == 0)
            {
                topPlugins.Append("none");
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

            string methodText = topMethod != null
                ? string.Format(
                    CultureInfo.InvariantCulture,
                    "{0} ({1:F1}ms)",
                    topMethod.DisplayName,
                    topMethodTicks * TicksToMs)
                : "engine/native/GPU";

            Plugin.Log.LogWarning(string.Format(
                CultureInfo.InvariantCulture,
                "[PerfDiag] HITCH {0:F1}ms (scene={1}) | GC=+{2}/{3}/{4} | LivePort={5:F2}ms | TopPlugins={6} | TopMethod={7}",
                frameMs,
                _activeSceneName,
                dg0,
                dg1,
                dg2,
                LiveSpinePortraitDriver.LastStepMs,
                topPlugins.ToString(),
                methodText));
        }

        private static int CountAllOfType(Type t)
        {
            if (t == null)
            {
                return -1;
            }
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

        private static void LogReport(string reason, bool includeObjectCounts)
        {
            if (Plugin.Log == null)
            {
                return;
            }
            float winSec = _intervalAccumSec > 0.05f ? _intervalAccumSec : 0.05f;
            float fps = _intervalFrames / winSec;
            float avgMs = _intervalFrames > 0 ? (winSec * 1000f / _intervalFrames) : 0f;
            float p95Ms = 0f;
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
                p95Ms = SortScratch[p95Idx];
            }

            int g0 = GC.CollectionCount(0);
            int g1 = GC.CollectionCount(1);
            int g2 = GC.CollectionCount(2);
            int dg0 = g0 - _intervalStartGc0;
            int dg1 = g1 - _intervalStartGc1;
            int dg2 = g2 - _intervalStartGc2;
            _intervalStartGc0 = g0;
            _intervalStartGc1 = g1;
            _intervalStartGc2 = g2;

            float gcMemMb = GC.GetTotalMemory(false) / (1024f * 1024f);
            float unityAllocMb = 0f;
            float unityReservedMb = 0f;
            try
            {
                unityAllocMb = Profiler.GetTotalAllocatedMemoryLong() / (1024f * 1024f);
                unityReservedMb = Profiler.GetTotalReservedMemoryLong() / (1024f * 1024f);
            }
            catch
            {
            }

            StringBuilder sb = new StringBuilder(2048);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "[PerfDiag] ===== {0} (win={1:F1}s scene={2}) =====\n",
                reason,
                winSec,
                _activeSceneName);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "FPS={0:F1} Avg={1:F1}ms P95={2:F1}ms Max={3:F1}ms Hitches(50/80/200)={4}/{5}/{6} Total={7}/{8}/{9}\n",
                fps,
                avgMs,
                p95Ms,
                _intervalMaxMs,
                _intervalHitches50,
                _intervalHitches80,
                _intervalHitches200,
                _totalHitches50,
                _totalHitches80,
                _totalHitches200);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "Mem: GC={0:F1}MB Unity={1:F1}/{2:F1}MB GCDelta={3}/{4}/{5} GCTotal={6}/{7}/{8}\n",
                gcMemMb,
                unityAllocMb,
                unityReservedMb,
                dg0,
                dg1,
                dg2,
                g0,
                g1,
                g2);
            sb.AppendFormat(
                CultureInfo.InvariantCulture,
                "LiveSpinePortrait: drivers={0} last={1:F2}ms avg={2:F2}ms max={3:F2}ms\n",
                LiveSpinePortraitDriver.ActiveDrivers.Count,
                LiveSpinePortraitDriver.LastStepMs,
                LiveSpinePortraitDriver.AvgStepMs,
                LiveSpinePortraitDriver.MaxStepMs);

            if (includeObjectCounts)
            {
                sb.AppendFormat(
                    CultureInfo.InvariantCulture,
                    "UnityObjects: GameObject={0} Texture2D={1} RenderTexture={2} Mesh={3} AudioClip={4} SkeletonAnimation={5}\n",
                    CountAllOfType(typeof(GameObject)),
                    CountAllOfType(typeof(Texture2D)),
                    CountAllOfType(typeof(RenderTexture)),
                    CountAllOfType(typeof(Mesh)),
                    CountAllOfType(AccessTools.TypeByName("UnityEngine.AudioClip")),
                    CountAllOfType(typeof(SkeletonAnimation)));
            }

            if (_deepProfilingEnabled)
            {
                RankedBuckets.Clear();
                for (int i = 0; i < Buckets.Count; i++)
                {
                    PluginBucket b = Buckets[i];
                    b.LastMsPerSec = (float)((b.IntervalTicks * TicksToMs) / winSec);
                    b.LastPeakFrameMs = (float)(b.IntervalPeakFrameTicks * TicksToMs);
                    b.LastCallsPerSec = b.IntervalCalls / winSec;
                    b.IntervalTicks = 0L;
                    b.IntervalPeakFrameTicks = 0L;
                    b.IntervalCalls = 0;
                    if (b.LastCallsPerSec > 0f || b.LastMsPerSec > 0f)
                    {
                        RankedBuckets.Add(b);
                    }
                }
                RankedBuckets.Sort(CompareBucketsDesc);

                sb.AppendFormat(
                    CultureInfo.InvariantCulture,
                    "--- Plugin CPU Ranking ({0} asm, {1} patched) ---\n",
                    _discoveredPluginCount,
                    _patchedMethodCount);
                for (int i = 0; i < RankedBuckets.Count; i++)
                {
                    PluginBucket b = RankedBuckets[i];
                    sb.AppendFormat(
                        CultureInfo.InvariantCulture,
                        "  #{0} {1}: {2:F2} ms/s | peak={3:F2} ms | calls/s={4:F0} | total={5:F2}s\n",
                        i + 1,
                        b.Name,
                        b.LastMsPerSec,
                        b.LastPeakFrameMs,
                        b.LastCallsPerSec,
                        (b.TotalTicks * TicksToMs) / 1000.0);
                }

                RankedMethods.Clear();
                for (int i = 0; i < Slots.Count; i++)
                {
                    MethodSlot s = Slots[i];
                    s.LastMsPerSec = (float)((s.IntervalTicks * TicksToMs) / winSec);
                    s.LastMaxCallMs = (float)(s.IntervalMaxCallTicks * TicksToMs);
                    s.LastCallsPerSec = (int)Math.Round(s.IntervalCalls / winSec);
                    s.IntervalTicks = 0L;
                    s.IntervalMaxCallTicks = 0L;
                    s.IntervalCalls = 0;
                    if (s.LastCallsPerSec > 0 || s.LastMsPerSec > 0f)
                    {
                        RankedMethods.Add(s);
                    }
                }
                RankedMethods.Sort(CompareMethodsDesc);

                int mLimit = Math.Min(MaxTopMethods, RankedMethods.Count);
                if (mLimit > 0)
                {
                    sb.AppendLine("--- Top 12 Methods (ms/s) ---");
                    for (int i = 0; i < mLimit; i++)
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
            }

            sb.AppendLine("[PerfDiag] ===== END =====");
            Plugin.Log.LogInfo(sb.ToString());

            _intervalAccumSec = 0f;
            _intervalFrames = 0;
            _intervalMaxMs = 0f;
            _intervalHitches50 = 0;
            _intervalHitches80 = 0;
            _intervalHitches200 = 0;
        }
    }

    internal sealed class GlobalPerfDiagnosticsBehaviour : MonoBehaviour
    {
        private void Update()
        {
            GlobalPerfDiagnostics.TickFrame();
        }
    }
}
