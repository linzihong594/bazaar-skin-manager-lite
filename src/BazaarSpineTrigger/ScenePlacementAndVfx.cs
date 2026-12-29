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
    internal sealed class ScenePlacementAnchor : MonoBehaviour
    {
        internal static readonly List<ScenePlacementAnchor> ActiveAnchors =
            new List<ScenePlacementAnchor>();

        public bool Captured;
        public Vector3 OrigLocalPosition;
        public Vector3 OrigLocalScale;
        public bool SkeletonScaleCaptured;
        public float OrigSkeletonLocalScaleX;
        public bool IsGraphic;
        public float ChildScaleYRatio = 1f;
        public GameObject SkinRoot;
        public Transform SkeletonTransform;
        public string PlacementName;
        public string Prefix;
        public bool IsLocalPlayer;
        public string LastLoggedKey;

        private void Awake()
        {
            if (!ActiveAnchors.Contains(this))
            {
                ActiveAnchors.Add(this);
            }
        }

        private void OnDestroy()
        {
            ActiveAnchors.Remove(this);
        }

        public void EnsureCaptured()
        {
            if (Captured)
            {
                return;
            }
            OrigLocalPosition = transform.localPosition;
            OrigLocalScale = transform.localScale;
            Captured = true;
        }

        public void EnsureSkeletonCaptured(Transform skelTr)
        {
            if (skelTr == null)
            {
                return;
            }
            if (!SkeletonScaleCaptured || SkeletonTransform != skelTr)
            {
                SkeletonTransform = skelTr;
                OrigSkeletonLocalScaleX = skelTr.localScale.x;
                SkeletonScaleCaptured = true;
            }
        }

        public void RestoreOriginal()
        {
            if (!Captured)
            {
                return;
            }
            transform.localPosition = OrigLocalPosition;
            transform.localScale = OrigLocalScale;
            if (SkeletonScaleCaptured && SkeletonTransform != null && SkeletonTransform != transform)
            {
                Vector3 skelScale = SkeletonTransform.localScale;
                skelScale.x = OrigSkeletonLocalScaleX;
                SkeletonTransform.localScale = skelScale;
            }
        }

        private void LateUpdate()
        {
            if (!Captured || !IsLocalPlayer)
            {
                return;
            }
            // Prevent original left-facing hero prefabs (Mak/Pygmalien/Stelle/Karnok)
            // or PvP transition timelines from horizontally mirroring the local player's custom skin.
            // Flip on SkeletonTransform itself when intermediate nodes exist so child localPositions
            // are never mirrored into a horizontal jump.
            Transform checkTr = SkeletonTransform != null ? SkeletonTransform : transform;
            if (checkTr.lossyScale.x < 0f)
            {
                if (SkeletonTransform != null && SkeletonTransform != transform)
                {
                    EnsureSkeletonCaptured(SkeletonTransform);
                }
                Vector3 s = checkTr.localScale;
                s.x = -s.x;
                checkTr.localScale = s;
            }
        }
    }

    internal static class ScenePlacementHelper
    {
        private const float WorldUnitsPerUiUnit = 0.01f;

        private static bool _skeletonGraphicChecked;
        private static Type _cachedSkeletonGraphicType;
        private static FieldInfo _skeletonGraphicDataAssetField;
        private static PropertyInfo _skeletonGraphicDataAssetProp;

        private static Type GetSkeletonGraphicType()
        {
            if (!_skeletonGraphicChecked)
            {
                _skeletonGraphicChecked = true;
                _cachedSkeletonGraphicType = AccessTools.TypeByName("Spine.Unity.SkeletonGraphic");
                if (_cachedSkeletonGraphicType != null)
                {
                    _skeletonGraphicDataAssetField = AccessTools.Field(
                        _cachedSkeletonGraphicType,
                        "skeletonDataAsset");
                    if (_skeletonGraphicDataAssetField == null)
                    {
                        _skeletonGraphicDataAssetProp = AccessTools.Property(
                            _cachedSkeletonGraphicType,
                            "skeletonDataAsset");
                    }
                }
            }
            return _cachedSkeletonGraphicType;
        }

        private static bool IsSkeletonGraphicComponent(Component comp)
        {
            if (comp == null)
            {
                return false;
            }
            Type graphicType = GetSkeletonGraphicType();
            return graphicType != null && graphicType.IsInstanceOfType(comp);
        }

        private static UnityEngine.Object GetSkeletonDataAssetCompat(Component skeleton)
        {
            if (skeleton == null)
            {
                return null;
            }
            if (IsSkeletonGraphicComponent(skeleton))
            {
                if (_skeletonGraphicDataAssetField != null)
                {
                    return _skeletonGraphicDataAssetField.GetValue(skeleton) as UnityEngine.Object;
                }
                if (_skeletonGraphicDataAssetProp != null)
                {
                    return _skeletonGraphicDataAssetProp.GetValue(skeleton, null) as UnityEngine.Object;
                }
                return null;
            }
            return SpineAnimationHelper.GetSkeletonDataAsset(skeleton);
        }

        private static List<Component> CollectSceneSkeletons(Transform root)
        {
            List<Component> result = new List<Component>();
            if (root == null)
            {
                return result;
            }
            Type skelAnimType = SpineAnimationHelper.SkeletonAnimationType;
            if (skelAnimType != null)
            {
                Component[] anims = root.GetComponentsInChildren(skelAnimType, true);
                if (anims != null)
                {
                    for (int i = 0; i < anims.Length; i++)
                    {
                        if (anims[i] != null)
                        {
                            result.Add(anims[i]);
                        }
                    }
                }
            }
            Type skelGraphicType = GetSkeletonGraphicType();
            if (skelGraphicType != null)
            {
                Component[] graphics = root.GetComponentsInChildren(skelGraphicType, true);
                if (graphics != null)
                {
                    for (int i = 0; i < graphics.Length; i++)
                    {
                        if (graphics[i] != null)
                        {
                            result.Add(graphics[i]);
                        }
                    }
                }
            }
            return result;
        }

        private static Transform ResolveSceneSkeletonTransform(Transform placementNode, Component skeleton)
        {
            if (placementNode == null || skeleton == null)
            {
                return null;
            }
            Transform cur = skeleton.transform;
            while (cur != null && cur.parent != placementNode)
            {
                cur = cur.parent;
            }
            return cur != null ? cur : skeleton.transform;
        }

        private static float GetChildScaleYRatio(Transform anchorTransform, Transform skeletonTransform)
        {
            if (anchorTransform == null || skeletonTransform == null || anchorTransform == skeletonTransform)
            {
                return 1f;
            }
            float prod = 1f;
            Transform cur = skeletonTransform;
            int guard = 0;
            while (cur != null && cur != anchorTransform && guard++ < 16)
            {
                float sy = Math.Abs(cur.localScale.y);
                if (sy > 0.0001f)
                {
                    prod *= sy;
                }
                cur = cur.parent;
            }
            return prod > 0.0001f ? prod : 1f;
        }

        private static float GetMainMenuOrigScaleY(GameObject skinRoot, string prefix, bool wantGraphic)
        {
            if (skinRoot == null)
            {
                return 0f;
            }
            Transform mainNode = skinRoot.transform.Find("MainMenu");
            if (mainNode == null)
            {
                return 0f;
            }
            List<Component> skeletons = CollectSceneSkeletons(mainNode);
            if (skeletons.Count == 0)
            {
                return 0f;
            }
            float fallbackSy = 0f;
            for (int i = 0; i < skeletons.Count; i++)
            {
                Component skeleton = skeletons[i];
                if (skeleton == null)
                {
                    continue;
                }
                Transform target = ResolveSceneSkeletonTransform(mainNode, skeleton);
                if (target == null)
                {
                    continue;
                }
                bool isGraphic = IsSkeletonGraphicComponent(skeleton) && (target is RectTransform);
                if (isGraphic != wantGraphic)
                {
                    continue;
                }
                float childRatio = GetChildScaleYRatio(target, skeleton.transform);
                ScenePlacementAnchor anchor = target.GetComponent<ScenePlacementAnchor>();
                float sy = (anchor != null && anchor.Captured)
                    ? Math.Abs(anchor.OrigLocalScale.y) * childRatio
                    : Math.Abs(target.localScale.y) * childRatio;
                if (sy <= 0.001f)
                {
                    continue;
                }
                if (!string.IsNullOrEmpty(prefix))
                {
                    UnityEngine.Object dataAsset = GetSkeletonDataAssetCompat(skeleton);
                    if (dataAsset != null && TriggerConfig.PrefixesEquivalent(dataAsset.name, prefix))
                    {
                        return sy;
                    }
                }
                if (fallbackSy <= 0f)
                {
                    fallbackSy = sy;
                }
            }
            return fallbackSy;
        }

        public static void RestoreIfAnchored(GameObject skinRoot, string placementName)
        {
            if (skinRoot == null || string.IsNullOrEmpty(placementName))
            {
                return;
            }
            Transform placementNode = skinRoot.transform.Find(placementName);
            if (placementNode == null)
            {
                return;
            }
            ScenePlacementAnchor[] anchors = placementNode.GetComponentsInChildren<ScenePlacementAnchor>(true);
            if (anchors == null)
            {
                return;
            }
            foreach (ScenePlacementAnchor anchor in anchors)
            {
                if (anchor == null)
                {
                    continue;
                }
                anchor.IsLocalPlayer = false;
                anchor.RestoreOriginal();
            }
        }

        public static void ApplyToScreenRoot(GameObject skinRoot, string placementName, bool isLocalPlayer)
        {
            if (skinRoot == null || string.IsNullOrEmpty(placementName))
            {
                return;
            }
            if (SpineAnimationHelper.SkeletonAnimationType == null && GetSkeletonGraphicType() == null)
            {
                return;
            }

            Transform placementNode = skinRoot.transform.Find(placementName);
            if (placementNode == null)
            {
                return;
            }

            if (!isLocalPlayer)
            {
                RestoreIfAnchored(skinRoot, placementName);
                return;
            }

            List<Component> skeletons = CollectSceneSkeletons(placementNode);
            if (skeletons.Count == 0)
            {
                return;
            }

            bool appliedAny = false;
            HashSet<int> appliedTargetIds = new HashSet<int>();
            for (int i = 0; i < skeletons.Count; i++)
            {
                Component skeleton = skeletons[i];
                if (skeleton == null)
                {
                    continue;
                }
                bool isGraphicComp = IsSkeletonGraphicComponent(skeleton);
                if (!isGraphicComp)
                {
                    LiveSpinePortraitHelper.TryCaptureMaterialFromSkeleton(skeleton);
                }
                UnityEngine.Object dataAsset = GetSkeletonDataAssetCompat(skeleton);
                if (dataAsset == null)
                {
                    continue;
                }
                if (dataAsset.name != null &&
                    dataAsset.name.StartsWith("OrigRuntime_", StringComparison.Ordinal))
                {
                    continue;
                }
                string prefix = TriggerConfig.NormalizePrefix(dataAsset.name);
                if (string.IsNullOrEmpty(prefix) || !TriggerConfig.IsManagedPrefix(prefix))
                {
                    continue;
                }

                Transform target = ResolveSceneSkeletonTransform(placementNode, skeleton);
                if (target == null)
                {
                    continue;
                }
                if (!appliedTargetIds.Add(target.GetInstanceID()))
                {
                    continue;
                }

                ScenePlacementAnchor anchor = target.GetComponent<ScenePlacementAnchor>();
                if (anchor == null)
                {
                    anchor = target.gameObject.AddComponent<ScenePlacementAnchor>();
                }
                anchor.EnsureCaptured();
                anchor.EnsureSkeletonCaptured(skeleton.transform);
                anchor.IsGraphic = isGraphicComp && (target is RectTransform);
                anchor.ChildScaleYRatio = GetChildScaleYRatio(target, skeleton.transform);
                anchor.SkinRoot = skinRoot;
                anchor.PlacementName = placementName;
                anchor.Prefix = prefix;
                anchor.IsLocalPlayer = true;

                float mainMenuScaleY = GetMainMenuOrigScaleY(skinRoot, prefix, anchor.IsGraphic);
                ApplyRuleToAnchor(anchor, mainMenuScaleY);
                appliedAny = true;
            }
            if (appliedAny)
            {
                SuppressNativeVfxUnder(placementNode);
            }
        }

        private static Type _particleSystemType;
        private static MethodInfo _particleStopMethod;
        private static readonly object[] ParticleStopArgs = new object[] { true };
        private static Type _skeletonRendererType;
        private static Type _skeletonGraphicType;
        private static Type _skeletonPartsRendererType;
        private static Type _vfxTriggerType;
        private static Type _vfxEventHandlerType;
        private static Type _boneFollowerType;
        private static bool _vfxTypesResolved;

        // Reusable scratch buffers for single-pass SuppressNativeVfxUnder (cleared in finally)
        private static bool _suppressingVfx;
        private static readonly List<Component> VfxComponentBuffer = new List<Component>(128);
        private static readonly HashSet<int> VfxSeenComponentIds = new HashSet<int>();
        private static readonly HashSet<int> VfxProtectedObjectIds = new HashSet<int>();
        private static readonly HashSet<int> VfxProtectedAncestorIds = new HashSet<int>();
        private static readonly HashSet<int> VfxOverlayMarkerObjectIds = new HashSet<int>();
        private static readonly HashSet<int> VfxDeactivatedObjectIds = new HashSet<int>();
        private static readonly List<Renderer> VfxRenderers = new List<Renderer>(32);
        private static readonly List<Component> VfxParticleSystems = new List<Component>(16);
        private static readonly List<Behaviour> VfxTriggers = new List<Behaviour>(8);
        private static readonly List<GameObject> VfxBoneFollowers = new List<GameObject>(16);

        private static void EnsureVfxTypes()
        {
            if (_vfxTypesResolved)
            {
                return;
            }
            _vfxTypesResolved = true;
            _particleSystemType = AccessTools.TypeByName("UnityEngine.ParticleSystem");
            if (_particleSystemType != null)
            {
                _particleStopMethod = AccessTools.Method(
                    _particleSystemType, "Stop", new Type[] { typeof(bool) });
            }
            _skeletonRendererType = AccessTools.TypeByName("Spine.Unity.SkeletonRenderer");
            _skeletonGraphicType = GetSkeletonGraphicType();
            _skeletonPartsRendererType = AccessTools.TypeByName("Spine.Unity.SkeletonPartsRenderer");
            _vfxTriggerType = AccessTools.TypeByName("SkeletonAnimationVfxTrigger");
            _vfxEventHandlerType = AccessTools.TypeByName("SpineAnimationVFXEventHandler");
            _boneFollowerType = AccessTools.TypeByName("Spine.Unity.BoneFollower");
        }

        private static bool IsPlacementRootName(string name)
        {
            if (string.IsNullOrEmpty(name))
            {
                return false;
            }
            return string.Equals(name, "MainMenu", StringComparison.Ordinal) ||
                string.Equals(name, "PvpScreen", StringComparison.Ordinal) ||
                string.Equals(name, "EndOfDayScreen", StringComparison.Ordinal) ||
                string.Equals(name, "EndOfGameScreen", StringComparison.Ordinal) ||
                string.Equals(name, "CollectionsScreen", StringComparison.Ordinal);
        }

        internal static Transform ResolvePlacementContainer(Transform node)
        {
            if (node == null)
            {
                return null;
            }
            Transform cur = node;
            for (int depth = 0; depth < 4 && cur != null; depth++)
            {
                if (IsPlacementRootName(cur.gameObject.name))
                {
                    return cur;
                }
                if (cur.gameObject.name != null &&
                    cur.gameObject.name.EndsWith("_SE_P", StringComparison.Ordinal))
                {
                    break;
                }
                cur = cur.parent;
            }
            return node;
        }

        private static bool IsAssignable(Type targetType, Type candidateType)
        {
            return targetType != null && (candidateType == targetType || targetType.IsAssignableFrom(candidateType));
        }

        private static void MarkProtectedSubtree(
            GameObject go,
            Transform stopAt,
            HashSet<int> protectedObjectIds,
            HashSet<int> protectedAncestorIds)
        {
            if (go == null)
            {
                return;
            }
            protectedObjectIds.Add(go.GetInstanceID());
            Transform cur = go.transform;
            while (cur != null)
            {
                int curId = cur.gameObject.GetInstanceID();
                if (!protectedAncestorIds.Add(curId))
                {
                    break;
                }
                if (cur == stopAt)
                {
                    break;
                }
                cur = cur.parent;
            }
        }

        internal static void SuppressNativeVfxUnder(Transform root)
        {
            if (root == null)
            {
                return;
            }
            EnsureVfxTypes();
            if (_suppressingVfx)
            {
                return;
            }
            _suppressingVfx = true;
            try
            {
                VfxComponentBuffer.Clear();
                VfxSeenComponentIds.Clear();
                VfxProtectedObjectIds.Clear();
                VfxProtectedAncestorIds.Clear();
                VfxOverlayMarkerObjectIds.Clear();
                VfxDeactivatedObjectIds.Clear();
                VfxRenderers.Clear();
                VfxParticleSystems.Clear();
                VfxTriggers.Clear();
                VfxBoneFollowers.Clear();

                Type skelAnimType = SpineAnimationHelper.SkeletonAnimationType;

                // Single-pass traversal of all components under root, deduplicated by GetInstanceID().
                root.GetComponentsInChildren<Component>(true, VfxComponentBuffer);
                int compCount = VfxComponentBuffer.Count;
                for (int i = 0; i < compCount; i++)
                {
                    Component comp = VfxComponentBuffer[i];
                    if (comp == null || !VfxSeenComponentIds.Add(comp.GetInstanceID()))
                    {
                        continue;
                    }

                    GameObject go = comp.gameObject;
                    if (go == null)
                    {
                        continue;
                    }

                    Type compType = comp.GetType();
                    if (IsAssignable(_skeletonRendererType, compType) ||
                        IsAssignable(skelAnimType, compType) ||
                        IsAssignable(_skeletonGraphicType, compType) ||
                        IsAssignable(_skeletonPartsRendererType, compType))
                    {
                        MarkProtectedSubtree(go, root, VfxProtectedObjectIds, VfxProtectedAncestorIds);
                        continue;
                    }

                    if (string.Equals(compType.Name, "WorldStandingOverlayMarker", StringComparison.Ordinal))
                    {
                        VfxOverlayMarkerObjectIds.Add(go.GetInstanceID());
                        continue;
                    }

                    Renderer renderer = comp as Renderer;
                    if (renderer != null)
                    {
                        VfxRenderers.Add(renderer);
                        if (string.Equals(go.name, "LivePortraitDisplay", StringComparison.Ordinal) ||
                            string.Equals(go.name, "LivePortraitPopOut", StringComparison.Ordinal))
                        {
                            MarkProtectedSubtree(go, root, VfxProtectedObjectIds, VfxProtectedAncestorIds);
                        }
                        continue;
                    }

                    if (_particleSystemType != null && _particleStopMethod != null &&
                        IsAssignable(_particleSystemType, compType))
                    {
                        VfxParticleSystems.Add(comp);
                        continue;
                    }

                    if (IsAssignable(_vfxTriggerType, compType) ||
                        IsAssignable(_vfxEventHandlerType, compType))
                    {
                        Behaviour beh = comp as Behaviour;
                        if (beh != null)
                        {
                            VfxTriggers.Add(beh);
                        }
                        continue;
                    }

                    if (_boneFollowerType != null && IsAssignable(_boneFollowerType, compType))
                    {
                        VfxBoneFollowers.Add(go);
                    }
                }

                // 1. Protect standing overlays that carry WorldStandingOverlayMarker + Renderer.
                if (VfxOverlayMarkerObjectIds.Count > 0)
                {
                    for (int i = 0; i < VfxRenderers.Count; i++)
                    {
                        Renderer r = VfxRenderers[i];
                        if (r != null && VfxOverlayMarkerObjectIds.Contains(r.gameObject.GetInstanceID()))
                        {
                            MarkProtectedSubtree(
                                r.gameObject,
                                root,
                                VfxProtectedObjectIds,
                                VfxProtectedAncestorIds);
                        }
                    }
                }

                // 2. Stop all ParticleSystems and deactivate their non-protected GameObjects.
                for (int i = 0; i < VfxParticleSystems.Count; i++)
                {
                    Component ps = VfxParticleSystems[i];
                    if (ps == null)
                    {
                        continue;
                    }
                    _particleStopMethod.Invoke(ps, ParticleStopArgs);
                    GameObject psGo = ps.gameObject;
                    int psGoId = psGo.GetInstanceID();
                    if (!VfxProtectedAncestorIds.Contains(psGoId) &&
                        VfxDeactivatedObjectIds.Add(psGoId) &&
                        psGo.activeSelf)
                    {
                        psGo.SetActive(false);
                    }
                }

                // 3. Disable all non-protected Renderers (ParticleSystemRenderer, MeshRenderer,
                //    SpriteRenderer, TrailRenderer, etc.) and deactivate non-ancestor GameObjects.
                for (int i = 0; i < VfxRenderers.Count; i++)
                {
                    Renderer r = VfxRenderers[i];
                    if (r == null)
                    {
                        continue;
                    }
                    GameObject rGo = r.gameObject;
                    int rGoId = rGo.GetInstanceID();
                    if (VfxProtectedObjectIds.Contains(rGoId))
                    {
                        continue;
                    }
                    if (r.enabled)
                    {
                        r.enabled = false;
                    }
                    if (!VfxProtectedAncestorIds.Contains(rGoId) &&
                        VfxDeactivatedObjectIds.Add(rGoId) &&
                        rGo.activeSelf)
                    {
                        rGo.SetActive(false);
                    }
                }

                // 4. Disable Spine VFX event triggers so animations cannot re-activate native VFX later.
                for (int i = 0; i < VfxTriggers.Count; i++)
                {
                    Behaviour beh = VfxTriggers[i];
                    if (beh != null && beh.enabled)
                    {
                        beh.enabled = false;
                    }
                }

                // 5. Deactivate non-protected BoneFollower containers (Follow snake23 / Follow root / etc.).
                for (int i = 0; i < VfxBoneFollowers.Count; i++)
                {
                    GameObject bfGo = VfxBoneFollowers[i];
                    if (bfGo == null)
                    {
                        continue;
                    }
                    int bfGoId = bfGo.GetInstanceID();
                    if (!VfxProtectedObjectIds.Contains(bfGoId) &&
                        !VfxProtectedAncestorIds.Contains(bfGoId) &&
                        VfxDeactivatedObjectIds.Add(bfGoId) &&
                        bfGo.activeSelf)
                    {
                        bfGo.SetActive(false);
                    }
                }
            }
            catch
            {
            }
            finally
            {
                VfxComponentBuffer.Clear();
                VfxSeenComponentIds.Clear();
                VfxProtectedObjectIds.Clear();
                VfxProtectedAncestorIds.Clear();
                VfxOverlayMarkerObjectIds.Clear();
                VfxDeactivatedObjectIds.Clear();
                VfxRenderers.Clear();
                VfxParticleSystems.Clear();
                VfxTriggers.Clear();
                VfxBoneFollowers.Clear();
                _suppressingVfx = false;
            }
        }

        internal static bool HasManagedCustomSkeleton(GameObject container)
        {
            if (container == null)
            {
                return false;
            }
            List<Component> skeletons = CollectSceneSkeletons(container.transform);
            if (skeletons.Count == 0)
            {
                return false;
            }
            for (int i = 0; i < skeletons.Count; i++)
            {
                Component skeleton = skeletons[i];
                if (skeleton == null)
                {
                    continue;
                }
                if (!IsSkeletonGraphicComponent(skeleton))
                {
                    LiveSpinePortraitHelper.TryCaptureMaterialFromSkeleton(skeleton);
                }
                UnityEngine.Object dataAsset = GetSkeletonDataAssetCompat(skeleton);
                if (dataAsset == null || string.IsNullOrEmpty(dataAsset.name))
                {
                    continue;
                }
                if (dataAsset.name.StartsWith("OrigRuntime_", StringComparison.Ordinal))
                {
                    continue;
                }
                string prefix = TriggerConfig.NormalizePrefix(dataAsset.name);
                if (!string.IsNullOrEmpty(prefix) && TriggerConfig.IsManagedPrefix(prefix))
                {
                    return true;
                }
            }
            return false;
        }

        private static void ApplyRuleToAnchor(ScenePlacementAnchor anchor, float mainMenuScaleY)
        {
            if (anchor == null || !anchor.Captured)
            {
                return;
            }
            float baseMult = 1f;
            if (TriggerConfig.AutoNormalizeScenes &&
                !string.Equals(anchor.PlacementName, "MainMenu", StringComparison.OrdinalIgnoreCase) &&
                mainMenuScaleY > 0.01f)
            {
                float childRatio = anchor.ChildScaleYRatio > 0.0001f ? anchor.ChildScaleYRatio : 1f;
                float sceneScaleY = Math.Abs(anchor.OrigLocalScale.y) * childRatio;
                if (sceneScaleY > 0.01f)
                {
                    float ratio = mainMenuScaleY / sceneScaleY;
                    if (Math.Abs(ratio - 1f) > 0.01f)
                    {
                        baseMult = Mathf.Clamp(ratio, 0.20f, 2.50f);
                    }
                }
            }

            ScenePlacementRule rule;
            if (!TriggerConfig.TryGetSceneRule(anchor.Prefix, anchor.PlacementName, out rule))
            {
                rule = ScenePlacementRule.Identity;
            }

            float finalMult = baseMult * rule.ScaleMultiplier;
            float offsetUnits = anchor.IsGraphic ? 1f : WorldUnitsPerUiUnit;
            float dx = rule.OffsetX * offsetUnits;
            float dy = rule.OffsetY * offsetUnits;

            // Official prefabs for Mak/Pygmalien/Stelle/Karnok use negative localScale.x
            // in PvpScreen (and Karnok in EndOfDay/EndOfGame) to flip left-facing vanilla art.
            // Keep the local player's custom Spine skin un-mirrored (world lossyScale.x > 0)
            // and compensate parentSignX on local X displacement so drag direction matches screen X.
            float parentSignX =
                (anchor.transform.parent != null && anchor.transform.parent.lossyScale.x < 0f)
                    ? -1f
                    : 1f;
            float unmirroredScaleX = Math.Abs(anchor.OrigLocalScale.x) * finalMult * parentSignX;

            Vector3 newScale = new Vector3(
                unmirroredScaleX,
                anchor.OrigLocalScale.y * finalMult,
                anchor.OrigLocalScale.z);
            Vector3 newPos = new Vector3(
                anchor.OrigLocalPosition.x + dx * parentSignX,
                anchor.OrigLocalPosition.y + dy,
                anchor.OrigLocalPosition.z);

            anchor.transform.localScale = newScale;
            anchor.transform.localPosition = newPos;

            // When intermediate child transforms between anchor and SkeletonTransform carry
            // negative localScale.x, apply the un-mirror flip idempotently on SkeletonTransform
            // itself (derived from OrigSkeletonLocalScaleX) instead of flipping anchor.localScale.x,
            // preventing intermediate child localPositions from jumping horizontally.
            Transform skelTr = anchor.SkeletonTransform;
            if (skelTr != null && skelTr != anchor.transform)
            {
                anchor.EnsureSkeletonCaptured(skelTr);
                float skelParentSignX =
                    (skelTr.parent != null && skelTr.parent.lossyScale.x < 0f)
                        ? -1f
                        : 1f;
                float desiredSkelX = Math.Abs(anchor.OrigSkeletonLocalScaleX) * skelParentSignX;
                Vector3 skelScale = skelTr.localScale;
                if (Math.Abs(skelScale.x - desiredSkelX) > 0.0001f)
                {
                    skelScale.x = desiredSkelX;
                    skelTr.localScale = skelScale;
                }
                if (skelTr.lossyScale.x < 0f)
                {
                    skelScale.x = -desiredSkelX;
                    skelTr.localScale = skelScale;
                }
            }

            string logKey = string.Format(
                CultureInfo.InvariantCulture,
                "{0}|{1}|{2:F3}|{3:F2}|{4:F2}|{5:F3}|{6:F4}|{7}",
                anchor.Prefix,
                anchor.PlacementName,
                baseMult,
                rule.OffsetX,
                rule.OffsetY,
                rule.ScaleMultiplier,
                newScale.x,
                anchor.IsGraphic ? "G" : "W");
            if (!string.Equals(anchor.LastLoggedKey, logKey, StringComparison.Ordinal))
            {
                anchor.LastLoggedKey = logKey;
                if (Plugin.Log != null)
                {
                    Plugin.Log.LogInfo(string.Format(
                        CultureInfo.InvariantCulture,
                        "ScenePlacement {0}.{1}: origPos=({2:F2},{3:F2}) origScale=({4:F4},{5:F4}) norm={6:F3} user=({7:F1},{8:F1},{9:F2}x) -> pos=({10:F2},{11:F2}) scale=({12:F4},{13:F4}) graphic={14}",
                        anchor.Prefix,
                        anchor.PlacementName,
                        anchor.OrigLocalPosition.x,
                        anchor.OrigLocalPosition.y,
                        anchor.OrigLocalScale.x,
                        anchor.OrigLocalScale.y,
                        baseMult,
                        rule.OffsetX,
                        rule.OffsetY,
                        rule.ScaleMultiplier,
                        newPos.x,
                        newPos.y,
                        newScale.x,
                        newScale.y,
                        anchor.IsGraphic));
                }
            }
        }

        public static void ReapplyAllLive()
        {
            for (int i = ScenePlacementAnchor.ActiveAnchors.Count - 1; i >= 0; i--)
            {
                ScenePlacementAnchor anchor = ScenePlacementAnchor.ActiveAnchors[i];
                if (anchor == null)
                {
                    ScenePlacementAnchor.ActiveAnchors.RemoveAt(i);
                    continue;
                }
                if (!anchor.IsLocalPlayer || !anchor.Captured)
                {
                    continue;
                }
                if (!TriggerConfig.IsManagedPrefix(anchor.Prefix))
                {
                    anchor.RestoreOriginal();
                    continue;
                }
                float mainMenuScaleY = GetMainMenuOrigScaleY(anchor.SkinRoot, anchor.Prefix, anchor.IsGraphic);
                ApplyRuleToAnchor(anchor, mainMenuScaleY);
                Transform plcNode =
                    (anchor.SkinRoot != null && !string.IsNullOrEmpty(anchor.PlacementName))
                        ? anchor.SkinRoot.transform.Find(anchor.PlacementName)
                        : null;
                SuppressNativeVfxUnder(plcNode != null ? plcNode : anchor.transform);
            }
        }
    }

    [HarmonyPatch]
    internal static class SkinEditSetVfxSuppressPatch
    {
        private static MethodBase TargetMethod()
        {
            Type skinEditType = AccessTools.TypeByName("SkinEdit.SkinEditComponent");
            if (skinEditType == null)
            {
                return null;
            }
            foreach (MethodInfo m in skinEditType.GetMethods(
                BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance))
            {
                if (string.Equals(m.Name, "SetVFX", StringComparison.Ordinal))
                {
                    ParameterInfo[] ps = m.GetParameters();
                    if (ps.Length >= 2 && ps[0].ParameterType == typeof(GameObject) && ps[1].ParameterType == typeof(bool))
                    {
                        return m;
                    }
                }
            }
            return null;
        }

        private static bool Prepare()
        {
            return TargetMethod() != null;
        }

        private static void Prefix(GameObject __0, ref bool __1)
        {
            if (!__1 || __0 == null || !TriggerConfig.HasAnyFeatureEnabled())
            {
                return;
            }
            try
            {
                if (ScenePlacementHelper.HasManagedCustomSkeleton(__0))
                {
                    __1 = false;
                    ScenePlacementHelper.SuppressNativeVfxUnder(
                        ScenePlacementHelper.ResolvePlacementContainer(__0.transform));
                }
            }
            catch
            {
            }
        }
    }

    [HarmonyPatch]
    internal static class SkinEditSetPlacementVfxPatch
    {
        private static MethodBase TargetMethod()
        {
            Type skinEditType = AccessTools.TypeByName("SkinEdit.SkinEditComponent");
            if (skinEditType == null)
            {
                return null;
            }
            return AccessTools.Method(skinEditType, "SetPlacement");
        }

        private static bool Prepare()
        {
            return TargetMethod() != null;
        }

        private static void Postfix(Component __instance, object[] __args)
        {
            if (__instance == null || !TriggerConfig.HasAnyFeatureEnabled())
            {
                return;
            }
            string placementName =
                __args != null && __args.Length > 0 && __args[0] != null
                    ? __args[0].ToString()
                    : string.Empty;
            if (string.IsNullOrEmpty(placementName) ||
                string.Equals(placementName, "PvpScreen", StringComparison.Ordinal))
            {
                // PvpScreen waits for AnimateMaterialsIn so _isHero proves local ownership.
                return;
            }
            try
            {
                // Synchronously apply scene placement & suppress native VFX (including
                // MeshRenderer VFX on Founder skins) the instant SetPlacement activates
                // EndOfDayScreen / EndOfGameScreen / MainMenu / CollectionsScreen,
                // eliminating even a 1-frame VFX flash on settlement screens.
                ScenePlacementHelper.ApplyToScreenRoot(__instance.gameObject, placementName, true);
            }
            catch
            {
            }
        }
    }
}
