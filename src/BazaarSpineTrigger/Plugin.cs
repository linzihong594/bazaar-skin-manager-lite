using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text.RegularExpressions;
using System.Threading;
using BepInEx;
using HarmonyLib;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace BazaarSpineTrigger
{
    [BepInPlugin(PluginGuid, PluginName, PluginVersion)]
    public sealed class Plugin : BaseUnityPlugin
    {
        public const string PluginGuid = "bazaar-skin-lite.spine-pvp-trigger";
        public const string PluginName = "Bazaar Spine PvP Trigger";
        public const string PluginVersion = "1.8.8";

        internal static BepInEx.Logging.ManualLogSource Log;
        internal static Plugin Instance;

        private static bool _audioListenerResolved;
        private static Type _audioListenerType;
        private static PropertyInfo _audioListenerPauseProp;
        private static PropertyInfo _audioListenerVolumeProp;

        private Harmony _harmony;
        private Behaviour _fallbackAudioListener;
        private bool _loggedFallbackAudioListener;
        private float _nextAudioListenerCheckTime;
        private float _nextConfigHotReloadCheck;
        private int _appliedConfigGeneration;

        private const float ConfigFallbackPollInterval = 5.0f;
        private const float AudioListenerCheckInterval = 2.0f;

        private void Awake()
        {
            Instance = this;
            Log = Logger;
            TriggerConfig.StartWatcher();
            TriggerConfig.ReloadIfNeeded(true);
            _appliedConfigGeneration = TriggerConfig.Generation;
            _nextConfigHotReloadCheck = Time.unscaledTime + ConfigFallbackPollInterval;
            SpineAnimationHelper.PreheatOriginalsAsync();
            AnimatedPortraitHelper.PreheatAsync();
            LiveSpinePortraitHelper.PreheatAsync();
            GlobalPerfDiagnostics.Initialize(gameObject);
            SceneManager.sceneLoaded += OnSceneLoaded;
            EnsureAudioListener(true);

            _harmony = new Harmony(PluginGuid);
            try
            {
                _harmony.PatchAll(typeof(Plugin).Assembly);
                Logger.LogInfo(
                    "BazaarSpineTrigger v" + PluginVersion + " ready (" + TriggerConfig.RuleCount +
                    " PvP rule(s), " + TriggerConfig.SceneRuleCount +
                    " scene rule(s), " + TriggerConfig.PortraitAnimRuleCount +
                    " portrait anim(s), " + TriggerConfig.LivePortraitRuleCount +
                    " live portrait(s), autoNormalize=" + TriggerConfig.AutoNormalizeScenes +
                    ", livePortrait=" + TriggerConfig.LivePortraitEnabled +
                    ", pvpPlayerOnly=" + TriggerConfig.PvpPlayerOnly + ").");
            }
            catch (Exception ex)
            {
                Logger.LogWarning("BazaarSpineTrigger patch failed: " + ex.Message);
            }
        }

        private void Start()
        {
            EnsureAudioListener(true);
            if (TriggerConfig.LivePortraitEnabled && TriggerConfig.LivePortraitRuleCount > 0)
            {
                LiveSpinePortraitHelper.TryCaptureMaterialFromScene();
            }
        }

        private void Update()
        {
            if (TriggerConfig.IsDirty || Time.unscaledTime >= _nextConfigHotReloadCheck)
            {
                _nextConfigHotReloadCheck = Time.unscaledTime + ConfigFallbackPollInterval;
                TriggerConfig.ReloadIfNeeded(false);
            }
            int currentGen = TriggerConfig.Generation;
            if (currentGen != _appliedConfigGeneration)
            {
                _appliedConfigGeneration = currentGen;
                GlobalPerfDiagnostics.SyncWithConfig(gameObject);
                ScenePlacementHelper.ReapplyAllLive();
                LiveSpinePortraitHelper.ReapplyAllLive();
                SpineAnimationHelper.PreheatOriginalsAsync();
                AnimatedPortraitHelper.PreheatAsync();
                AnimatedPortraitHelper.RefreshRegistrations();
                LiveSpinePortraitHelper.PreheatAsync();
            }
            if (AnimatedPortraitHelper.ShouldScan)
            {
                AnimatedPortraitHelper.ScanAndAttach();
            }
        }

        private void OnSceneLoaded(Scene scene, LoadSceneMode mode)
        {
            GlobalPerfDiagnostics.OnSceneLoaded(scene.name);
            AnimatedPortraitHelper.OnSceneLoaded();
            EnsureAudioListener(true);
            if (TriggerConfig.LivePortraitEnabled && TriggerConfig.LivePortraitRuleCount > 0)
            {
                LiveSpinePortraitHelper.TryCaptureMaterialFromScene();
            }
        }

        private void OnDestroy()
        {
            SceneManager.sceneLoaded -= OnSceneLoaded;
            GlobalPerfDiagnostics.Shutdown();
            TriggerConfig.DisposeWatcher();
            LiveSpinePortraitHelper.ClearAll();
            AnimatedPortraitHelper.ClearAll();
            SpineAnimationHelper.ClearCache();
            if (_harmony != null)
            {
                _harmony.UnpatchSelf();
            }
        }

        private static void EnsureAudioListenerBindings()
        {
            if (_audioListenerResolved)
            {
                return;
            }
            _audioListenerResolved = true;
            _audioListenerType = AccessTools.TypeByName("UnityEngine.AudioListener");
            if (_audioListenerType != null)
            {
                _audioListenerPauseProp = AccessTools.Property(_audioListenerType, "pause");
                _audioListenerVolumeProp = AccessTools.Property(_audioListenerType, "volume");
            }
        }

        internal void EnsureAudioListener(bool force = true)
        {
            try
            {
                float now = Time.unscaledTime;
                if (!force && now < _nextAudioListenerCheckTime)
                {
                    return;
                }
                _nextAudioListenerCheckTime = now + AudioListenerCheckInterval;

                EnsureAudioListenerBindings();
                Type listenerType = _audioListenerType;
                if (listenerType == null)
                {
                    return;
                }

                bool otherActiveListener = false;
                UnityEngine.Object[] all = UnityObjectHelper.FindSceneObjects(listenerType);
                if (all != null)
                {
                    foreach (UnityEngine.Object obj in all)
                    {
                        Behaviour b = obj as Behaviour;
                        if (b == null || ReferenceEquals(b, _fallbackAudioListener))
                        {
                            continue;
                        }
                        if (b.enabled && b.gameObject != null && b.gameObject.activeInHierarchy)
                        {
                            otherActiveListener = true;
                            break;
                        }
                    }
                }

                if (otherActiveListener)
                {
                    if (_fallbackAudioListener != null && _fallbackAudioListener.enabled)
                    {
                        _fallbackAudioListener.enabled = false;
                    }
                    return;
                }

                if (_fallbackAudioListener == null)
                {
                    _fallbackAudioListener = gameObject.GetComponent(listenerType) as Behaviour;
                    if (_fallbackAudioListener == null)
                    {
                        _fallbackAudioListener = gameObject.AddComponent(listenerType) as Behaviour;
                    }
                }
                if (_fallbackAudioListener != null && !_fallbackAudioListener.enabled)
                {
                    _fallbackAudioListener.enabled = true;
                }

                // Ensure global Unity AudioListener is unpaused and audible
                if (_audioListenerPauseProp != null && _audioListenerPauseProp.CanWrite)
                {
                    object paused = _audioListenerPauseProp.GetValue(null, null);
                    if (paused is bool && (bool)paused)
                    {
                        _audioListenerPauseProp.SetValue(null, false, null);
                    }
                }
                if (_audioListenerVolumeProp != null && _audioListenerVolumeProp.CanWrite)
                {
                    object volObj = _audioListenerVolumeProp.GetValue(null, null);
                    if (volObj is float && (float)volObj <= 0.001f)
                    {
                        _audioListenerVolumeProp.SetValue(null, 1.0f, null);
                    }
                }

                if (!_loggedFallbackAudioListener && _fallbackAudioListener != null && _fallbackAudioListener.enabled)
                {
                    _loggedFallbackAudioListener = true;
                    Logger.LogInfo(
                        "Enabled fallback Unity AudioListener so custom skin AudioSource voices are audible.");
                }
            }
            catch (Exception ex)
            {
                if (!_loggedFallbackAudioListener)
                {
                    _loggedFallbackAudioListener = true;
                    Logger.LogWarning("AudioListener guard failed: " + ex.Message);
                }
            }
        }

        internal static void RunDelayed(IEnumerator routine)
        {
            if (Instance != null && routine != null)
            {
                Instance.StartCoroutine(routine);
            }
        }
    }

    [HarmonyPatch]
    internal static class AudioSourcePlayListenerPatch
    {
        private static Type _audioSourceType;

        private static bool Prepare()
        {
            _audioSourceType = AccessTools.TypeByName("UnityEngine.AudioSource");
            return TargetMethod() != null;
        }

        private static MethodBase TargetMethod()
        {
            return _audioSourceType == null
                ? null
                : AccessTools.Method(_audioSourceType, "Play", Type.EmptyTypes);
        }

        private static void Prefix()
        {
            Plugin inst = Plugin.Instance;
            if (inst != null)
            {
                inst.EnsureAudioListener(false);
            }
        }
    }

    [HarmonyPatch]
    internal static class AudioSourcePlayOneShotListenerPatch
    {
        private static Type _audioSourceType;
        private static Type _audioClipType;

        private static bool Prepare()
        {
            _audioSourceType = AccessTools.TypeByName("UnityEngine.AudioSource");
            _audioClipType = AccessTools.TypeByName("UnityEngine.AudioClip");
            return TargetMethod() != null;
        }

        private static MethodBase TargetMethod()
        {
            if (_audioSourceType == null || _audioClipType == null)
            {
                return null;
            }
            return AccessTools.Method(
                _audioSourceType,
                "PlayOneShot",
                new Type[] { _audioClipType, typeof(float) });
        }

        private static void Prefix()
        {
            Plugin inst = Plugin.Instance;
            if (inst != null)
            {
                inst.EnsureAudioListener(false);
            }
        }
    }


    internal static class UnityObjectHelper
    {
        private static bool _resolved;
        private static MethodInfo _findByTypeMethod;
        private static object _sortModeNone;
        private static MethodInfo _findLegacyMethod;

        private static void EnsureResolved()
        {
            if (_resolved)
            {
                return;
            }
            _resolved = true;
            try
            {
                Type sortModeType = AccessTools.TypeByName("UnityEngine.FindObjectsSortMode");
                if (sortModeType != null)
                {
                    _findByTypeMethod = AccessTools.Method(
                        typeof(UnityEngine.Object),
                        "FindObjectsByType",
                        new[] { typeof(Type), sortModeType });
                    if (_findByTypeMethod != null)
                    {
                        _sortModeNone = Enum.ToObject(sortModeType, 0);
                    }
                }
            }
            catch
            {
                _findByTypeMethod = null;
            }

            if (_findByTypeMethod == null)
            {
                _findLegacyMethod = AccessTools.Method(
                    typeof(UnityEngine.Object),
                    "FindObjectsOfType",
                    new[] { typeof(Type) });
            }
        }

        public static UnityEngine.Object[] FindSceneObjects(Type targetType)
        {
            if (targetType == null)
            {
                return null;
            }
            EnsureResolved();
            try
            {
                if (_findByTypeMethod != null)
                {
                    return _findByTypeMethod.Invoke(null, new object[] { targetType, _sortModeNone }) as UnityEngine.Object[];
                }
                if (_findLegacyMethod != null)
                {
                    return _findLegacyMethod.Invoke(null, new object[] { targetType }) as UnityEngine.Object[];
                }
            }
            catch
            {
            }
            return null;
        }
    }

}
