using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Threading;
using HarmonyLib;
using Spine;
using Spine.Unity;
using UnityEngine;
using UnityEngine.Rendering;

namespace BazaarSpineTrigger
{
    internal sealed class LiveSpinePortraitAsset
    {
        public string CacheKey;
        public string SkelDir;
        public DateTime SkelWriteUtc;
        public SkeletonDataAsset DataAsset;
        public Shader PrimaryShader;
        public List<UnityEngine.Object> OwnedObjects;
        public long LastUsedTick;

        public bool IsAlive()
        {
            return DataAsset != null && DataAsset.GetSkeletonData(true) != null;
        }

        public void Touch()
        {
            LastUsedTick = DateTime.UtcNow.Ticks;
        }

        public void DisposeResources()
        {
            if (OwnedObjects != null)
            {
                for (int i = 0; i < OwnedObjects.Count; i++)
                {
                    if (OwnedObjects[i] != null)
                    {
                        UnityEngine.Object.Destroy(OwnedObjects[i]);
                    }
                }
                OwnedObjects.Clear();
            }
            DataAsset = null;
        }
    }

    internal sealed class LiveSpinePortraitDriver : MonoBehaviour
    {
        internal static readonly List<LiveSpinePortraitDriver> ActiveDrivers =
            new List<LiveSpinePortraitDriver>();

        // Plan B: Offscreen orthographic Camera -> 512x512 ARGB32 RenderTexture ->
        // geometric open-top rounded-arch Mesh attached to host PortraitSprite.
        // Completely immune to URP 3D SpriteMask/Stencil conflicts across all hero boards.
        // IMPORTANT: The Bazaar's default URP renderer (UniversalRenderer-PC-Overlay)
        // has m_OpaqueLayerMask = m_TransparentLayerMask = 0x0F37 (layers 0,1,2,4,5,8,9,10,11).
        // Layer 31 is EXCLUDED by URP! Layer 4 (Water) is included in 0x0F37 and 0xFFFFFFFF
        // across all quality presets and unused by tabletop board objects (and stage is at y=-4000).
        private const int RenderTextureSize = 512;
        private const float TargetFrameInterval = 1f / 30f;
        private const float MaxAccumulatedDelta = 0.25f;
        private const int OffscreenLayer = 4;
        private const float StageViewSize = 4.0f;
        private const float RefCanvasSize = 1024f;
        private const float LiveDataScale = 0.01f;

        // Calibrated open-top frame geometry matching portrait_frame.py (1024x1024 reference)
        private const float InnerLeft = 62f;
        private const float InnerRight = 962f;
        private const float InnerBottomFromTop = 938f;
        private const float BottomCornerRadius = 18f;
        // Horizontal split V coordinate separating the lower body inside the gold frame
        // from the upper pop-out crown rendered above the gold arch rim (matches PortraitArchGeometry.CrownSplitV).
        private const float CrownSplitV = 23f / 32f;
        private const int PopOutSortingOrderOffset = 2;

        private static int _nextStageSlot;

        private SpriteRenderer _hostSr;
        private Sprite _origSprite;
        private string _skinName;
        private string _prefix;
        private LivePortraitRule _rule;
        private LiveSpinePortraitAsset _asset;

        // Isolated offscreen stage
        private GameObject _stageGo;
        private GameObject _camGo;
        private Camera _offscreenCam;
        private RenderTexture _renderTexture;
        private RenderPipeline.StandardRequest _renderRequest;
        private GameObject _spineGo;
        private SkeletonAnimation _skelAnim;
        private MeshRenderer _spineRenderer;
        private MeshFilter _spineMeshFilter;

        // On-board display meshes: lower body inside frame + upper pop-out crown above frame
        private GameObject _displayGo;
        private Mesh _displayMesh;
        private GameObject _popOutGo;
        private Mesh _popOutMesh;
        private Material _displayMat;
        private MeshRenderer _displayRenderer;
        private MeshRenderer _popOutRenderer;

        private int[] _hiddenSlotIndices;
        private string _resolvedAnimName;
        private bool _pausedBySwap;
        private bool _hostHidden;
        private bool _wasRendering;
        private bool _forceRenderNextFrame;
        private float _renderAccumDt;
        private int _lastSortingLayerId = int.MinValue;
        private int _lastSortingOrder = int.MinValue;
        private float _diagLogAt = -1f;
        private bool _diagLogged;

        public string Prefix
        {
            get { return _prefix; }
        }

        public bool IsHealthy
        {
            get
            {
                return _hostSr != null && _skelAnim != null && _skelAnim.valid &&
                    _offscreenCam != null && _renderTexture != null &&
                    _displayGo != null && _popOutGo != null &&
                    _asset != null && _asset.IsAlive();
            }
        }

        private void Awake()
        {
            if (!ActiveDrivers.Contains(this))
            {
                ActiveDrivers.Add(this);
            }
        }

        private void OnDestroy()
        {
            ActiveDrivers.Remove(this);
            CleanupAllAndRestoreHost();
        }

        public bool Configure(
            SpriteRenderer hostSr,
            Sprite origSprite,
            string skinName,
            string prefix,
            LivePortraitRule rule,
            LiveSpinePortraitAsset asset)
        {
            CleanupAllAndRestoreHost();

            if (hostSr == null || origSprite == null || asset == null || !asset.IsAlive())
            {
                return false;
            }

            _hostSr = hostSr;
            _origSprite = origSprite;
            _skinName = skinName;
            _prefix = prefix;
            _rule = rule;
            _asset = asset;
            _pausedBySwap = false;
            _lastSortingLayerId = int.MinValue;
            _lastSortingOrder = int.MinValue;

            // Disable legacy sprite-sheet driver on the same host if present
            AnimatedPortraitDriver legacyDriver = hostSr.GetComponent<AnimatedPortraitDriver>();
            if (legacyDriver != null && legacyDriver.enabled)
            {
                legacyDriver.enabled = false;
            }

            try
            {
                Bounds sb = origSprite.bounds;
                float bw = Math.Max(0.01f, sb.size.x);
                float bh = Math.Max(0.01f, sb.size.y);
                float ppu = origSprite.pixelsPerUnit;
                float side = (ppu > 0.01f && origSprite.rect.width > 0f && origSprite.rect.height > 0f)
                    ? (Math.Max(origSprite.rect.width, origSprite.rect.height) / ppu)
                    : Math.Max(bw, bh);
                if (float.IsNaN(side) || float.IsInfinity(side) || side <= 0.01f)
                {
                    side = Math.Max(bw, bh);
                }

                // 1. Allocate 512x512 transparent RenderTexture (~1.0 MB VRAM, 56% lower fill/VRAM than 768)
                //    Use RenderTextureDescriptor with 16-bit depth matching Unity 6 URP expectations.
                RenderTextureDescriptor rtDesc = new RenderTextureDescriptor(
                    RenderTextureSize,
                    RenderTextureSize,
                    RenderTextureFormat.ARGB32,
                    16);
                rtDesc.useMipMap = false;
                rtDesc.autoGenerateMips = false;
                rtDesc.msaaSamples = 1;
                rtDesc.sRGB = QualitySettings.activeColorSpace == ColorSpace.Linear;
                _renderTexture = new RenderTexture(rtDesc);
                _renderTexture.name = "BazaarSpineTrigger/live_portrait_rt_" + prefix;
                _renderTexture.wrapMode = TextureWrapMode.Clamp;
                _renderTexture.filterMode = FilterMode.Bilinear;
                _renderTexture.Create();

                // 2. Build isolated offscreen stage far outside game world on dedicated layer 4
                int slot = (_nextStageSlot++) % 32;
                _stageGo = new GameObject("LivePortraitStage_" + prefix);
                _stageGo.layer = OffscreenLayer;
                _stageGo.transform.position = new Vector3(slot * 60f, -4000f, 0f);
                _stageGo.transform.rotation = Quaternion.identity;
                _stageGo.transform.localScale = Vector3.one;

                // 3. Orthographic offscreen camera covering exactly [-2, +2] x [-2, +2] (4x4)
                //    Camera stays disabled and is rendered manually at 30fps in LateUpdate().
                _camGo = new GameObject("LivePortraitCamera");
                _camGo.layer = OffscreenLayer;
                _camGo.transform.SetParent(_stageGo.transform, false);
                _camGo.transform.localPosition = new Vector3(0f, 0f, -10f);
                _camGo.transform.localRotation = Quaternion.identity;

                _offscreenCam = _camGo.AddComponent<Camera>();
                _offscreenCam.orthographic = true;
                _offscreenCam.orthographicSize = StageViewSize * 0.5f;
                _offscreenCam.aspect = 1.0f;
                _offscreenCam.nearClipPlane = 0.1f;
                _offscreenCam.farClipPlane = 40f;
                _offscreenCam.clearFlags = CameraClearFlags.SolidColor;
                _offscreenCam.backgroundColor = new Color(0f, 0f, 0f, 0f);
                _offscreenCam.cullingMask = 1 << OffscreenLayer;
                _offscreenCam.depth = -100f;
                _offscreenCam.allowHDR = false;
                _offscreenCam.allowMSAA = false;
                _offscreenCam.depthTextureMode = DepthTextureMode.None;
                _offscreenCam.useOcclusionCulling = false;
                _offscreenCam.targetTexture = _renderTexture;
                _offscreenCam.enabled = false;
                ConfigureUrpCameraData(_camGo);
                _renderRequest = new RenderPipeline.StandardRequest();
                _renderRequest.destination = _renderTexture;

                // 4. Real-time Spine 4.2 SkeletonAnimation on the offscreen stage (no SpriteMask/Stencil)
                _spineGo = new GameObject("LiveSpineSkeleton");
                _spineGo.layer = OffscreenLayer;
                _spineGo.transform.SetParent(_stageGo.transform, false);
                _spineGo.transform.localRotation = Quaternion.identity;

                _skelAnim = SkeletonAnimation.AddToGameObject(_spineGo, asset.DataAsset, false);
                if (_skelAnim == null)
                {
                    CleanupAllAndRestoreHost();
                    return false;
                }

                _skelAnim.pmaVertexColors = true;
                _skelAnim.clearStateOnDisable = false;
                _skelAnim.UpdateTiming = UpdateTiming.ManualUpdate;
                _skelAnim.updateWhenInvisible = UpdateMode.FullUpdate;
                _skelAnim.UpdateMode = UpdateMode.FullUpdate;
                _skelAnim.maskInteraction = SpriteMaskInteraction.None;
                _skelAnim.Initialize(true, false);

                if (!_skelAnim.valid || _skelAnim.Skeleton == null)
                {
                    CleanupAllAndRestoreHost();
                    return false;
                }

                // Disable Unity per-frame Update/LateUpdate on SkeletonAnimation; we step manually at 30fps.
                _skelAnim.enabled = false;
                _spineRenderer = _spineGo.GetComponent<MeshRenderer>();
                _spineMeshFilter = _spineGo.GetComponent<MeshFilter>();
                RebuildHiddenSlots();
                _skelAnim.UpdateLocal += OnSkeletonUpdateLocal;

                _resolvedAnimName = ResolveAnimationName(_skelAnim.Skeleton.Data, _rule.Animation);
                if (!string.IsNullOrEmpty(_resolvedAnimName) && _skelAnim.AnimationState != null)
                {
                    _skelAnim.AnimationState.SetAnimation(0, _resolvedAnimName, true);
                }

                ApplyPlacement();

                // Evaluate frame 0 & render immediately so RenderTexture has valid pixels before frame 1
                _renderAccumDt = 0f;
                _forceRenderNextFrame = false;
                _wasRendering = true;
                StepAndRender(0f);

                // 5. Build dual-layer square-canvas display meshes on host PortraitSprite:
                //    - Lower body (LivePortraitDisplay, hostSr.sortingOrder): rounded-bottom body inside gold frame
                //    - Upper crown (LivePortraitPopOut, hostSr.sortingOrder + 2): open-top crown above gold arch
                _displayMesh = BuildOpenBodyMesh(side);
                _popOutMesh = BuildPopOutCrownMesh(side);
                _displayMat = LiveSpinePortraitHelper.CreateDisplayMaterial(hostSr, _renderTexture, prefix);
                if (_displayMesh == null || _popOutMesh == null || _displayMat == null)
                {
                    CleanupAllAndRestoreHost();
                    return false;
                }

                // Slight -Z offset prevents coplanar Z-fighting with PortraitSprite / backgroundRenderer;
                // centered at (0, 0) to stay 1:1 aligned with the 1024x1024 square preview reference frame.
                Vector3 centeredLocalPos = new Vector3(0f, 0f, -0.002f);

                _displayGo = new GameObject("LivePortraitDisplay");
                _displayGo.layer = hostSr.gameObject.layer;
                _displayGo.transform.SetParent(hostSr.transform, false);
                _displayGo.transform.localPosition = centeredLocalPos;
                _displayGo.transform.localRotation = Quaternion.identity;
                _displayGo.transform.localScale = Vector3.one;

                MeshFilter mf = _displayGo.AddComponent<MeshFilter>();
                mf.sharedMesh = _displayMesh;
                _displayRenderer = _displayGo.AddComponent<MeshRenderer>();
                _displayRenderer.sharedMaterial = _displayMat;
                _displayRenderer.shadowCastingMode = ShadowCastingMode.Off;
                _displayRenderer.receiveShadows = false;
                _displayRenderer.lightProbeUsage = LightProbeUsage.Off;
                _displayRenderer.reflectionProbeUsage = ReflectionProbeUsage.Off;

                _popOutGo = new GameObject("LivePortraitPopOut");
                _popOutGo.layer = hostSr.gameObject.layer;
                _popOutGo.transform.SetParent(hostSr.transform, false);
                _popOutGo.transform.localPosition = centeredLocalPos;
                _popOutGo.transform.localRotation = Quaternion.identity;
                _popOutGo.transform.localScale = Vector3.one;

                MeshFilter popMf = _popOutGo.AddComponent<MeshFilter>();
                popMf.sharedMesh = _popOutMesh;
                _popOutRenderer = _popOutGo.AddComponent<MeshRenderer>();
                _popOutRenderer.sharedMaterial = _displayMat;
                _popOutRenderer.shadowCastingMode = ShadowCastingMode.Off;
                _popOutRenderer.receiveShadows = false;
                _popOutRenderer.lightProbeUsage = LightProbeUsage.Off;
                _popOutRenderer.reflectionProbeUsage = ReflectionProbeUsage.Off;

                SyncSorting(true);
                HideHostSprite();

                _diagLogAt = Time.unscaledTime + 3.5f;
                _diagLogged = false;

                if (Plugin.Log != null)
                {
                    Plugin.Log.LogInfo(string.Format(
                        CultureInfo.InvariantCulture,
                        "Attached LiveSpinePortrait (PlanB RT {0}x{0}) on {1} for {2}: anim={3}, " +
                        "hiddenSlots={4}/{5}, side={6:F2} (bounds={7:F2}x{8:F2}), stagePos=({9:F3},{10:F3}), " +
                        "stageScale={11:F4}, sorting=({12},{13}/{14}), skelShader={15}, displayShader={16}",
                        RenderTextureSize,
                        hostSr.gameObject.name,
                        prefix,
                        _resolvedAnimName ?? "<none>",
                        _hiddenSlotIndices != null ? _hiddenSlotIndices.Length : 0,
                        _skelAnim.Skeleton.Slots.Count,
                        side,
                        bw,
                        bh,
                        _spineGo.transform.localPosition.x,
                        _spineGo.transform.localPosition.y,
                        _spineGo.transform.localScale.x,
                        hostSr.sortingLayerID,
                        hostSr.sortingOrder,
                        _popOutRenderer != null ? _popOutRenderer.sortingOrder : hostSr.sortingOrder,
                        asset.PrimaryShader != null ? asset.PrimaryShader.name : "<null>",
                        _displayMat.shader != null ? _displayMat.shader.name : "<null>"));
                }
                return true;
            }
            catch (Exception ex)
            {
                if (Plugin.Log != null)
                {
                    Plugin.Log.LogWarning(
                        "Failed configuring LiveSpinePortrait (PlanB) for " + prefix + ": " + ex.Message);
                }
                CleanupAllAndRestoreHost();
                return false;
            }
        }

        public void ReapplyFromConfig()
        {
            if (_hostSr == null || string.IsNullOrEmpty(_skinName))
            {
                return;
            }
            LivePortraitRule newRule;
            if (!TriggerConfig.LivePortraitEnabled ||
                !TriggerConfig.TryGetLivePortrait(_skinName, out newRule))
            {
                if (Plugin.Log != null)
                {
                    Plugin.Log.LogInfo("Disabling LiveSpinePortrait for " + _prefix + " after config reload.");
                }
                CleanupAllAndRestoreHost();
                UnityEngine.Object.Destroy(this);
                return;
            }

            bool dirChanged = !string.Equals(_rule.SkelDir, newRule.SkelDir, StringComparison.OrdinalIgnoreCase);
            bool animChanged = !string.Equals(_rule.Animation, newRule.Animation, StringComparison.Ordinal);
            _rule = newRule;

            if (dirChanged)
            {
                LiveSpinePortraitAsset reloaded = LiveSpinePortraitHelper.GetOrLoadAsset(_prefix, _rule);
                if (reloaded != null)
                {
                    Configure(_hostSr, _origSprite, _skinName, _prefix, _rule, reloaded);
                }
                return;
            }

            RebuildHiddenSlots();
            if (animChanged && _skelAnim != null && _skelAnim.valid && _skelAnim.AnimationState != null)
            {
                string nextAnim = ResolveAnimationName(_skelAnim.Skeleton.Data, _rule.Animation);
                if (!string.IsNullOrEmpty(nextAnim) &&
                    !string.Equals(nextAnim, _resolvedAnimName, StringComparison.Ordinal))
                {
                    _resolvedAnimName = nextAnim;
                    _skelAnim.AnimationState.SetAnimation(0, _resolvedAnimName, true);
                }
            }
            ApplyPlacement();
            _renderAccumDt = 0f;
            _forceRenderNextFrame = false;
            StepAndRender(0f);
        }

        private void RebuildHiddenSlots()
        {
            _hiddenSlotIndices = null;
            if (_skelAnim == null || _skelAnim.Skeleton == null ||
                _rule.HideSlots == null || _rule.HideSlots.Length == 0)
            {
                return;
            }
            HashSet<string> hideSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            for (int i = 0; i < _rule.HideSlots.Length; i++)
            {
                hideSet.Add(_rule.HideSlots[i]);
            }
            ExposedList<Slot> slots = _skelAnim.Skeleton.Slots;
            List<int> indices = new List<int>();
            for (int i = 0; i < slots.Count; i++)
            {
                Slot s = slots.Items[i];
                if (s != null && s.Data != null && hideSet.Contains(s.Data.Name))
                {
                    indices.Add(i);
                }
            }
            if (indices.Count > 0)
            {
                _hiddenSlotIndices = indices.ToArray();
            }
        }

        private void OnSkeletonUpdateLocal(ISkeletonAnimation animated)
        {
            if (_hiddenSlotIndices == null || _skelAnim == null || _skelAnim.Skeleton == null)
            {
                return;
            }
            ExposedList<Slot> slots = _skelAnim.Skeleton.Slots;
            Slot[] items = slots.Items;
            int count = slots.Count;
            for (int i = 0; i < _hiddenSlotIndices.Length; i++)
            {
                int idx = _hiddenSlotIndices[i];
                if (idx >= 0 && idx < count)
                {
                    Slot slot = items[idx];
                    if (slot != null)
                    {
                        slot.Attachment = null;
                        slot.A = 0f;
                    }
                }
            }
        }

        private void ApplyPlacement()
        {
            if (_spineGo == null)
            {
                return;
            }
            float sc = _rule.Scale > 0.05f ? _rule.Scale : 1f;
            float lx = ((_rule.RxNorm - 0.5f) * sc + (_rule.OffsetX / RefCanvasSize)) * StageViewSize;
            float ly = ((0.5f - _rule.RyNorm) * sc - (_rule.OffsetY / RefCanvasSize)) * StageViewSize;
            float s = (_rule.PpuNorm * sc * StageViewSize) / LiveDataScale;

            _spineGo.transform.localPosition = new Vector3(lx, ly, 0f);
            _spineGo.transform.localScale = new Vector3(s, s, 1f);
        }

        private void StepAndRender(float dt)
        {
            if (_skelAnim == null || !_skelAnim.valid || _offscreenCam == null || _renderTexture == null)
            {
                return;
            }
            if (!_renderTexture.IsCreated())
            {
                _renderTexture.Create();
            }
            if (_spineRenderer != null && !_spineRenderer.enabled)
            {
                _spineRenderer.enabled = true;
            }
            _skelAnim.Update(dt);
            _skelAnim.LateUpdate();
            ExpandOffscreenMeshBounds();
            if (_renderRequest != null && RenderPipeline.SupportsRenderRequest(_offscreenCam, _renderRequest))
            {
                RenderPipeline.SubmitRenderRequest(_offscreenCam, _renderRequest);
            }
            else
            {
                _offscreenCam.Render();
            }
        }

        private void ExpandOffscreenMeshBounds()
        {
            if (_spineGo == null)
            {
                return;
            }
            if (_spineMeshFilter == null)
            {
                _spineMeshFilter = _spineGo.GetComponent<MeshFilter>();
            }
            Mesh mesh = _spineMeshFilter != null ? _spineMeshFilter.sharedMesh : null;
            if (mesh == null)
            {
                return;
            }
            Vector3 lp = _spineGo.transform.localPosition;
            Vector3 ls = _spineGo.transform.localScale;
            float sx = Math.Abs(ls.x) > 0.0001f ? Math.Abs(ls.x) : 1f;
            float sy = Math.Abs(ls.y) > 0.0001f ? Math.Abs(ls.y) : 1f;
            Vector3 stageCenterInSkel = new Vector3(-lp.x / sx, -lp.y / sy, 0f);
            Vector3 halfExt = new Vector3(StageViewSize / sx, StageViewSize / sy, 2f);
            Bounds b = mesh.bounds;
            b.Encapsulate(stageCenterInSkel - halfExt);
            b.Encapsulate(stageCenterInSkel + halfExt);
            mesh.bounds = b;
        }

        private void SyncSorting(bool force)
        {
            if (_hostSr == null || _displayRenderer == null)
            {
                return;
            }
            int layerId = _hostSr.sortingLayerID;
            int order = _hostSr.sortingOrder;
            if (!force && layerId == _lastSortingLayerId && order == _lastSortingOrder)
            {
                return;
            }
            _lastSortingLayerId = layerId;
            _lastSortingOrder = order;

            _displayRenderer.sortingLayerID = layerId;
            _displayRenderer.sortingOrder = order;
            if (_popOutRenderer != null)
            {
                _popOutRenderer.sortingLayerID = layerId;
                _popOutRenderer.sortingOrder = Math.Min(32767, order + PopOutSortingOrderOffset);
            }
        }

        private void SetPausedBySwap(bool paused)
        {
            if (paused)
            {
                if (!_pausedBySwap)
                {
                    _pausedBySwap = true;
                    _wasRendering = false;
                    _renderAccumDt = 0f;
                    if (_displayGo != null)
                    {
                        _displayGo.SetActive(false);
                    }
                    if (_popOutGo != null)
                    {
                        _popOutGo.SetActive(false);
                    }
                    if (_offscreenCam != null && _offscreenCam.enabled)
                    {
                        _offscreenCam.enabled = false;
                    }
                    RestoreHostSprite();
                }
            }
            else if (_pausedBySwap)
            {
                _pausedBySwap = false;
                if (_displayGo != null)
                {
                    _displayGo.SetActive(true);
                }
                if (_popOutGo != null)
                {
                    _popOutGo.SetActive(true);
                }
                HideHostSprite();
                _forceRenderNextFrame = true;
                _renderAccumDt = 0f;
            }
        }

        private void HideHostSprite()
        {
            if (_hostSr == null)
            {
                return;
            }
            if (!_hostSr.forceRenderingOff)
            {
                _hostSr.forceRenderingOff = true;
            }
            _hostHidden = true;
        }

        private void RestoreHostSprite()
        {
            if (_hostSr != null && _hostHidden)
            {
                _hostSr.forceRenderingOff = false;
            }
            _hostHidden = false;
        }

        private void LateUpdate()
        {
            if (_hostSr == null || _displayGo == null || _popOutGo == null || _skelAnim == null || _offscreenCam == null)
            {
                return;
            }
            if (_asset == null || !_asset.IsAlive() || _renderTexture == null)
            {
                CleanupAllAndRestoreHost();
                return;
            }

            // Keep Unity layer synchronized with host PortraitSprite
            int hostLayer = _hostSr.gameObject.layer;
            if (_displayGo.layer != hostLayer)
            {
                _displayGo.layer = hostLayer;
            }
            if (_popOutGo.layer != hostLayer)
            {
                _popOutGo.layer = hostLayer;
            }

            // Respect temporary in-combat portrait swaps (e.g. PortraitSwapSystem)
            Sprite current = _hostSr.sprite;
            bool swappedAway = current != null && !object.ReferenceEquals(current, _origSprite);
            if (swappedAway)
            {
                SetPausedBySwap(true);
                return;
            }
            if (_pausedBySwap)
            {
                SetPausedBySwap(false);
            }

            if (_offscreenCam.enabled)
            {
                _offscreenCam.enabled = false;
            }

            bool shouldRender = _hostSr.enabled && _hostSr.gameObject.activeInHierarchy;
            if (_displayRenderer != null && _displayRenderer.enabled != shouldRender)
            {
                _displayRenderer.enabled = shouldRender;
            }
            if (_popOutRenderer != null && _popOutRenderer.enabled != shouldRender)
            {
                _popOutRenderer.enabled = shouldRender;
            }

            if (shouldRender)
            {
                if (!_wasRendering)
                {
                    _wasRendering = true;
                    _forceRenderNextFrame = true;
                }
                float dt = Time.deltaTime;
                if (dt < 0f)
                {
                    dt = 0f;
                }
                else if (dt > MaxAccumulatedDelta)
                {
                    dt = MaxAccumulatedDelta;
                }
                _renderAccumDt += dt;
                bool needRender = _forceRenderNextFrame ||
                    _renderAccumDt >= TargetFrameInterval ||
                    !_renderTexture.IsCreated();
                if (needRender)
                {
                    float stepDt = _renderAccumDt;
                    if (stepDt > MaxAccumulatedDelta)
                    {
                        stepDt = MaxAccumulatedDelta;
                    }
                    _renderAccumDt = 0f;
                    _forceRenderNextFrame = false;
                    StepAndRender(stepDt);
                }
            }
            else
            {
                _wasRendering = false;
                _renderAccumDt = 0f;
            }

            SyncSorting(false);
            HideHostSprite();

            // Prevent unexpected horizontal mirroring on display quads
            if (_displayGo.transform.lossyScale.x < 0f)
            {
                Vector3 ls = _displayGo.transform.localScale;
                ls.x = -ls.x;
                _displayGo.transform.localScale = ls;
            }
            if (_popOutGo.transform.lossyScale.x < 0f)
            {
                Vector3 ls = _popOutGo.transform.localScale;
                ls.x = -ls.x;
                _popOutGo.transform.localScale = ls;
            }

            if (!_diagLogged && _diagLogAt > 0f && Time.unscaledTime >= _diagLogAt)
            {
                _diagLogged = true;
                LogRuntimeSnapshot();
            }
        }

        private void LogRuntimeSnapshot()
        {
            if (Plugin.Log == null || _hostSr == null || _displayGo == null)
            {
                return;
            }
            try
            {
                int skelVerts = (_spineMeshFilter != null && _spineMeshFilter.sharedMesh != null)
                    ? _spineMeshFilter.sharedMesh.vertexCount
                    : -1;
                Plugin.Log.LogInfo(string.Format(
                    CultureInfo.InvariantCulture,
                    "LiveSpinePortrait PlanB snapshot {0}: manualFps=30 rtSize={1} rtCreated={2} skelVerts={3} " +
                    "dispEn={4} popEn={5} layer=(h:{6},d:{7},off:{8}) sort=(h:{9},d:{10},p:{11}) " +
                    "dispShader={12} paused={13} hostEn={14}",
                    _prefix,
                    RenderTextureSize,
                    _renderTexture != null && _renderTexture.IsCreated(),
                    skelVerts,
                    _displayRenderer != null && _displayRenderer.enabled,
                    _popOutRenderer != null && _popOutRenderer.enabled,
                    _hostSr.gameObject.layer,
                    _displayGo.layer,
                    OffscreenLayer,
                    _hostSr.sortingOrder,
                    _displayRenderer != null ? _displayRenderer.sortingOrder : -999,
                    _popOutRenderer != null ? _popOutRenderer.sortingOrder : -999,
                    (_displayMat != null && _displayMat.shader != null) ? _displayMat.shader.name : "<null>",
                    _pausedBySwap,
                    _hostSr.enabled));
            }
            catch
            {
            }
        }

        private void CleanupAllAndRestoreHost()
        {
            if (_skelAnim != null)
            {
                try
                {
                    _skelAnim.UpdateLocal -= OnSkeletonUpdateLocal;
                }
                catch
                {
                }
                _skelAnim = null;
            }
            if (_offscreenCam != null)
            {
                _offscreenCam.targetTexture = null;
                _offscreenCam = null;
            }
            _renderRequest = null;
            if (_renderTexture != null)
            {
                try
                {
                    _renderTexture.Release();
                }
                catch
                {
                }
                UnityEngine.Object.Destroy(_renderTexture);
                _renderTexture = null;
            }
            _spineRenderer = null;
            _spineMeshFilter = null;
            _displayRenderer = null;
            _popOutRenderer = null;
            _wasRendering = false;
            _forceRenderNextFrame = false;
            _renderAccumDt = 0f;

            if (_displayGo != null)
            {
                UnityEngine.Object.Destroy(_displayGo);
                _displayGo = null;
            }
            if (_displayMesh != null)
            {
                UnityEngine.Object.Destroy(_displayMesh);
                _displayMesh = null;
            }
            if (_popOutGo != null)
            {
                UnityEngine.Object.Destroy(_popOutGo);
                _popOutGo = null;
            }
            if (_popOutMesh != null)
            {
                UnityEngine.Object.Destroy(_popOutMesh);
                _popOutMesh = null;
            }
            if (_displayMat != null)
            {
                UnityEngine.Object.Destroy(_displayMat);
                _displayMat = null;
            }
            if (_stageGo != null)
            {
                UnityEngine.Object.Destroy(_stageGo);
                _stageGo = null;
                _camGo = null;
                _spineGo = null;
            }
            RestoreHostSprite();
        }

        private static Mesh BuildOpenBodyMesh(float side)
        {
            // Lower rounded-rectangle body inside the gold frame matching PortraitArchGeometry.BuildOpenBody:
            // u in [62/1024, 962/1024], v in [86/1024, CrownSplitV], r_bot=18/1024.
            float leftU = InnerLeft / RefCanvasSize;
            float rightU = InnerRight / RefCanvasSize;
            float botV = (RefCanvasSize - InnerBottomFromTop) / RefCanvasSize;
            float splitV = CrownSplitV;
            float rU = BottomCornerRadius / RefCanvasSize;
            float rV = BottomCornerRadius / RefCanvasSize;

            List<Vector2> rimUv = new List<Vector2>(38);
            // Clockwise perimeter in UV space (so triangles face -Z toward camera):
            // 1. Split line left -> right
            rimUv.Add(new Vector2(leftU, splitV));
            rimUv.Add(new Vector2(rightU, splitV));
            // 2. Bottom-right rounded corner (angle 0 -> -pi/2)
            const int arcSegs = 12;
            float brCx = rightU - rU;
            float brCy = botV + rV;
            for (int i = 0; i <= arcSegs; i++)
            {
                float ang = -(float)(Math.PI * 0.5 * i / arcSegs);
                rimUv.Add(new Vector2(
                    brCx + rU * (float)Math.Cos(ang),
                    brCy + rV * (float)Math.Sin(ang)));
            }
            // 3. Bottom-left rounded corner (angle -pi/2 -> -pi)
            float blCx = leftU + rU;
            float blCy = botV + rV;
            for (int i = 0; i <= arcSegs; i++)
            {
                float ang = -(float)(Math.PI * 0.5 + Math.PI * 0.5 * i / arcSegs);
                rimUv.Add(new Vector2(
                    blCx + rU * (float)Math.Cos(ang),
                    blCy + rV * (float)Math.Sin(ang)));
            }

            int nRim = rimUv.Count;
            Vector3[] verts = new Vector3[nRim + 1];
            Vector2[] uvs = new Vector2[nRim + 1];
            Color[] colors = new Color[nRim + 1];

            // Vertex 0: center fan hub inside body
            float hubU = 0.5f;
            float hubV = (botV + splitV) * 0.5f;
            verts[0] = new Vector3((hubU - 0.5f) * side, (hubV - 0.5f) * side, 0f);
            uvs[0] = new Vector2(hubU, hubV);
            colors[0] = Color.white;

            for (int i = 0; i < nRim; i++)
            {
                Vector2 uv = rimUv[i];
                verts[i + 1] = new Vector3((uv.x - 0.5f) * side, (uv.y - 0.5f) * side, 0f);
                uvs[i + 1] = uv;
                colors[i + 1] = Color.white;
            }

            int[] tris = new int[nRim * 3];
            for (int i = 0; i < nRim; i++)
            {
                int next = (i + 1) % nRim;
                tris[i * 3] = 0;
                tris[i * 3 + 1] = i + 1;
                tris[i * 3 + 2] = next + 1;
            }

            Mesh mesh = new Mesh();
            mesh.name = "BazaarSpineTrigger/open_body_mesh";
            mesh.vertices = verts;
            mesh.uv = uvs;
            mesh.colors = colors;
            mesh.triangles = tris;
            mesh.RecalculateNormals();
            mesh.bounds = new Bounds(Vector3.zero, new Vector3(side, side, 0.5f));
            return mesh;
        }

        private static Mesh BuildPopOutCrownMesh(float side)
        {
            // Upper pop-out crown quad matching PortraitArchGeometry.BuildOpenCrown:
            // u in [62/1024, 962/1024], v in [CrownSplitV, 1.0], joining BuildOpenBodyMesh seamlessly.
            float leftU = InnerLeft / RefCanvasSize;
            float rightU = InnerRight / RefCanvasSize;
            float splitV = CrownSplitV;
            float topV = 1.0f;

            Vector2[] uvs = new Vector2[]
            {
                new Vector2(leftU, splitV),
                new Vector2(leftU, topV),
                new Vector2(rightU, topV),
                new Vector2(rightU, splitV)
            };
            Vector3[] verts = new Vector3[4];
            Color[] colors = new Color[4];
            for (int i = 0; i < 4; i++)
            {
                verts[i] = new Vector3((uvs[i].x - 0.5f) * side, (uvs[i].y - 0.5f) * side, 0f);
                colors[i] = Color.white;
            }
            // Clockwise winding in XY so triangles face -Z toward camera
            int[] tris = new int[] { 0, 1, 2, 0, 2, 3 };

            Mesh mesh = new Mesh();
            mesh.name = "BazaarSpineTrigger/popout_crown_mesh";
            mesh.vertices = verts;
            mesh.uv = uvs;
            mesh.colors = colors;
            mesh.triangles = tris;
            mesh.RecalculateNormals();
            mesh.bounds = new Bounds(Vector3.zero, new Vector3(side, side, 0.5f));
            return mesh;
        }

        private static void ConfigureUrpCameraData(GameObject camGo)
        {
            try
            {
                Type urpCamDataType = AccessTools.TypeByName(
                    "UnityEngine.Rendering.Universal.UniversalAdditionalCameraData");
                if (urpCamDataType == null)
                {
                    return;
                }
                Component data = camGo.GetComponent(urpCamDataType);
                if (data == null)
                {
                    data = camGo.AddComponent(urpCamDataType);
                }
                if (data == null)
                {
                    return;
                }
                SelectMinimalOffscreenRenderer(urpCamDataType, data);
                SetEnumIntProperty(urpCamDataType, data, "requiresDepthOption", 0);
                SetEnumIntProperty(urpCamDataType, data, "requiresColorOption", 0);
                SetBoolProperty(urpCamDataType, data, "stopNaN", false);
                SetBoolProperty(urpCamDataType, data, "renderPostProcessing", false);
                SetBoolProperty(urpCamDataType, data, "renderShadows", false);
                SetBoolProperty(urpCamDataType, data, "requiresDepthTexture", false);
                SetBoolProperty(urpCamDataType, data, "requiresColorTexture", false);
                SetBoolProperty(urpCamDataType, data, "allowXRRendering", false);
            }
            catch
            {
            }
        }

        private static void SelectMinimalOffscreenRenderer(Type urpCamDataType, object camData)
        {
            try
            {
                RenderPipelineAsset pipeline = GraphicsSettings.currentRenderPipeline;
                if (pipeline == null)
                {
                    return;
                }
                Type urpAssetType = AccessTools.TypeByName(
                    "UnityEngine.Rendering.Universal.UniversalRenderPipelineAsset");
                Type urpRendererDataType = AccessTools.TypeByName(
                    "UnityEngine.Rendering.Universal.UniversalRendererData");
                if (urpAssetType == null || urpRendererDataType == null ||
                    !urpAssetType.IsInstanceOfType(pipeline))
                {
                    return;
                }

                PropertyInfo listProp = AccessTools.Property(urpAssetType, "rendererDataList");
                Array list = listProp != null ? listProp.GetValue(pipeline, null) as Array : null;
                if (list == null)
                {
                    FieldInfo listField = AccessTools.Field(urpAssetType, "m_RendererDataList");
                    list = listField != null ? listField.GetValue(pipeline) as Array : null;
                }
                if (list == null || list.Length == 0)
                {
                    return;
                }

                int mask = 1 << OffscreenLayer;
                int selected = -1;
                int minFeatures = int.MaxValue;
                PropertyInfo opaqueProp = AccessTools.Property(urpRendererDataType, "opaqueLayerMask");
                PropertyInfo transProp = AccessTools.Property(urpRendererDataType, "transparentLayerMask");
                PropertyInfo featProp = AccessTools.Property(urpRendererDataType, "rendererFeatures");

                for (int i = 0; i < list.Length; i++)
                {
                    object item = list.GetValue(i);
                    if (item == null || !urpRendererDataType.IsInstanceOfType(item))
                    {
                        continue;
                    }
                    int opaqueMask = ReadLayerMaskValue(opaqueProp, item);
                    int transMask = ReadLayerMaskValue(transProp, item);
                    if ((opaqueMask & transMask & mask) == 0)
                    {
                        continue;
                    }
                    int featCount = 0;
                    if (featProp != null)
                    {
                        System.Collections.ICollection feats =
                            featProp.GetValue(item, null) as System.Collections.ICollection;
                        if (feats != null)
                        {
                            featCount = feats.Count;
                        }
                    }
                    if (featCount < minFeatures)
                    {
                        minFeatures = featCount;
                        selected = i;
                    }
                }

                if (selected >= 0)
                {
                    MethodInfo setRenderer = AccessTools.Method(
                        urpCamDataType, "SetRenderer", new Type[] { typeof(int) });
                    if (setRenderer != null)
                    {
                        setRenderer.Invoke(camData, new object[] { selected });
                    }
                }
            }
            catch
            {
            }
        }

        private static int ReadLayerMaskValue(PropertyInfo prop, object target)
        {
            if (prop == null || target == null)
            {
                return 0;
            }
            object val = prop.GetValue(target, null);
            if (val is LayerMask)
            {
                return ((LayerMask)val).value;
            }
            if (val is int)
            {
                return (int)val;
            }
            return 0;
        }

        private static void SetEnumIntProperty(Type t, object target, string propName, int intVal)
        {
            PropertyInfo p = AccessTools.Property(t, propName);
            if (p != null && p.CanWrite && p.PropertyType.IsEnum)
            {
                p.SetValue(target, Enum.ToObject(p.PropertyType, intVal), null);
            }
        }

        private static void SetBoolProperty(Type t, object target, string propName, bool val)
        {
            PropertyInfo p = AccessTools.Property(t, propName);
            if (p != null && p.CanWrite && p.PropertyType == typeof(bool))
            {
                p.SetValue(target, val, null);
            }
        }

        private static string ResolveAnimationName(SkeletonData data, string requested)
        {
            if (data == null || data.Animations == null || data.Animations.Count == 0)
            {
                return null;
            }
            if (!string.IsNullOrEmpty(requested))
            {
                Spine.Animation exact = data.FindAnimation(requested);
                if (exact != null)
                {
                    return exact.Name;
                }
                for (int i = 0; i < data.Animations.Count; i++)
                {
                    Spine.Animation a = data.Animations.Items[i];
                    if (a != null && string.Equals(a.Name, requested, StringComparison.OrdinalIgnoreCase))
                    {
                        return a.Name;
                    }
                }
            }
            Spine.Animation idleUpper = data.FindAnimation("Idle");
            if (idleUpper != null)
            {
                return idleUpper.Name;
            }
            Spine.Animation idleLower = data.FindAnimation("idle");
            if (idleLower != null)
            {
                return idleLower.Name;
            }
            return data.Animations.Items[0] != null ? data.Animations.Items[0].Name : null;
        }
    }

    internal static class LiveSpinePortraitHelper
    {
        private sealed class PreloadedLiveFiles
        {
            public string AtlasPath;
            public string JsonPath;
            public DateTime AtlasWriteUtc;
            public DateTime JsonWriteUtc;
            public string AtlasContent;
            public string JsonContent;
            public List<string> PageFiles;
            public List<DateTime> PageWriteUtcs;
            public List<byte[]> PageBytes;
        }

        private const int MaxCachedLiveAssets = 2;
        private const int MaxPreloadedDirs = 4;
        private const long MaxPreloadTextBytes = 16L * 1024L * 1024L;
        private const long MaxPreloadPngBytes = 32L * 1024L * 1024L;
        private const float LiveDataScale = 0.01f;

        private static readonly Dictionary<string, LiveSpinePortraitAsset> CachedAssets =
            new Dictionary<string, LiveSpinePortraitAsset>(StringComparer.OrdinalIgnoreCase);
        private static readonly HashSet<string> LoggedWarnings =
            new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        private static readonly object PreloadSync = new object();
        private static readonly Dictionary<string, PreloadedLiveFiles> PreloadedFiles =
            new Dictionary<string, PreloadedLiveFiles>(StringComparer.OrdinalIgnoreCase);

        private static Material _cachedGameSpineMaterial;

        internal static bool HasCachedSpineMaterial
        {
            get { return _cachedGameSpineMaterial != null && _cachedGameSpineMaterial.shader != null; }
        }

        public static void PreheatAsync()
        {
            List<string> dirs = TriggerConfig.GetAllLivePortraitSkelDirs();
            if (dirs == null || dirs.Count == 0)
            {
                return;
            }
            List<string> toPreload = new List<string>(dirs.Count);
            for (int i = 0; i < dirs.Count; i++)
            {
                string d = dirs[i];
                if (string.IsNullOrEmpty(d))
                {
                    continue;
                }
                string key = d.Trim().ToLowerInvariant();
                LiveSpinePortraitAsset cached;
                if (CachedAssets.TryGetValue(key, out cached) && cached != null && cached.IsAlive())
                {
                    continue;
                }
                toPreload.Add(d);
            }
            if (toPreload.Count == 0)
            {
                return;
            }
            ThreadPool.QueueUserWorkItem(delegate
            {
                int loaded = 0;
                for (int i = 0; i < toPreload.Count && loaded < MaxPreloadedDirs; i++)
                {
                    string skelDir = toPreload[i];
                    if (string.IsNullOrEmpty(skelDir))
                    {
                        continue;
                    }
                    try
                    {
                        if (!Directory.Exists(skelDir))
                        {
                            continue;
                        }
                        string atlasPath = FindFirstFile(skelDir, "skeleton.atlas", "*.atlas", "*.atlas.txt");
                        string jsonPath = FindFirstFile(skelDir, "skeleton.json", "*.json");
                        if (string.IsNullOrEmpty(atlasPath) || string.IsNullOrEmpty(jsonPath))
                        {
                            continue;
                        }
                        FileInfo atlasFi = new FileInfo(atlasPath);
                        FileInfo jsonFi = new FileInfo(jsonPath);
                        if (!atlasFi.Exists || !jsonFi.Exists ||
                            atlasFi.Length <= 0 || atlasFi.Length > MaxPreloadTextBytes ||
                            jsonFi.Length <= 0 || jsonFi.Length > MaxPreloadTextBytes)
                        {
                            continue;
                        }
                        DateTime atlasWriteUtc = atlasFi.LastWriteTimeUtc;
                        DateTime jsonWriteUtc = jsonFi.LastWriteTimeUtc;
                        string cacheKey = skelDir.Trim().ToLowerInvariant();
                        lock (PreloadSync)
                        {
                            PreloadedLiveFiles existing;
                            if (PreloadedFiles.TryGetValue(cacheKey, out existing) &&
                                existing != null &&
                                existing.JsonWriteUtc == jsonWriteUtc &&
                                existing.AtlasWriteUtc == atlasWriteUtc &&
                                existing.JsonContent != null &&
                                existing.AtlasContent != null &&
                                existing.PageBytes != null &&
                                existing.PageBytes.Count > 0)
                            {
                                loaded++;
                                continue;
                            }
                        }

                        string atlasContent = File.ReadAllText(atlasPath);
                        List<string> pageFiles = ParseAtlasPageFiles(atlasContent, skelDir);
                        if (pageFiles.Count == 0)
                        {
                            continue;
                        }
                        List<DateTime> pageWriteUtcs = new List<DateTime>(pageFiles.Count);
                        List<byte[]> pageBytes = new List<byte[]>(pageFiles.Count);
                        bool pagesOk = true;
                        for (int p = 0; p < pageFiles.Count; p++)
                        {
                            FileInfo pngFi = new FileInfo(pageFiles[p]);
                            if (!pngFi.Exists || pngFi.Length <= 0 || pngFi.Length > MaxPreloadPngBytes)
                            {
                                pagesOk = false;
                                break;
                            }
                            pageWriteUtcs.Add(pngFi.LastWriteTimeUtc);
                            pageBytes.Add(File.ReadAllBytes(pageFiles[p]));
                        }
                        if (!pagesOk)
                        {
                            continue;
                        }

                        string jsonContent = File.ReadAllText(jsonPath);
                        PreloadedLiveFiles entry = new PreloadedLiveFiles();
                        entry.AtlasPath = atlasPath;
                        entry.JsonPath = jsonPath;
                        entry.AtlasWriteUtc = atlasWriteUtc;
                        entry.JsonWriteUtc = jsonWriteUtc;
                        entry.AtlasContent = atlasContent;
                        entry.JsonContent = jsonContent;
                        entry.PageFiles = pageFiles;
                        entry.PageWriteUtcs = pageWriteUtcs;
                        entry.PageBytes = pageBytes;

                        lock (PreloadSync)
                        {
                            if (PreloadedFiles.Count >= MaxPreloadedDirs &&
                                !PreloadedFiles.ContainsKey(cacheKey))
                            {
                                break;
                            }
                            PreloadedFiles[cacheKey] = entry;
                        }
                        loaded++;
                    }
                    catch
                    {
                    }
                }
            });
        }

        private static PreloadedLiveFiles TryConsumePreloadedFiles(
            string cacheKey,
            string atlasPath,
            string jsonPath,
            DateTime expectedJsonWriteUtc)
        {
            PreloadedLiveFiles entry;
            lock (PreloadSync)
            {
                if (!PreloadedFiles.TryGetValue(cacheKey, out entry))
                {
                    return null;
                }
                PreloadedFiles.Remove(cacheKey);
            }
            if (entry == null ||
                string.IsNullOrEmpty(entry.AtlasContent) ||
                string.IsNullOrEmpty(entry.JsonContent) ||
                entry.PageFiles == null ||
                entry.PageBytes == null ||
                entry.PageWriteUtcs == null ||
                entry.PageFiles.Count == 0 ||
                entry.PageFiles.Count != entry.PageBytes.Count ||
                entry.PageFiles.Count != entry.PageWriteUtcs.Count ||
                entry.JsonWriteUtc != expectedJsonWriteUtc ||
                !string.Equals(entry.AtlasPath, atlasPath, StringComparison.OrdinalIgnoreCase) ||
                !string.Equals(entry.JsonPath, jsonPath, StringComparison.OrdinalIgnoreCase))
            {
                return null;
            }
            try
            {
                if (File.GetLastWriteTimeUtc(atlasPath) != entry.AtlasWriteUtc)
                {
                    return null;
                }
                for (int i = 0; i < entry.PageFiles.Count; i++)
                {
                    if (entry.PageBytes[i] == null ||
                        !File.Exists(entry.PageFiles[i]) ||
                        File.GetLastWriteTimeUtc(entry.PageFiles[i]) != entry.PageWriteUtcs[i])
                    {
                        return null;
                    }
                }
                return entry;
            }
            catch
            {
                return null;
            }
        }

        internal static bool TryCaptureMaterialFromScene()
        {
            if (HasCachedSpineMaterial)
            {
                return true;
            }
            try
            {
                UnityEngine.Object[] renderers = UnityObjectHelper.FindSceneObjects(typeof(SkeletonRenderer));
                if (renderers != null)
                {
                    for (int i = 0; i < renderers.Length; i++)
                    {
                        Component skel = renderers[i] as Component;
                        if (skel == null)
                        {
                            continue;
                        }
                        TryCaptureMaterialFromSkeleton(skel);
                        if (HasCachedSpineMaterial)
                        {
                            return true;
                        }
                    }
                }
            }
            catch
            {
            }
            return HasCachedSpineMaterial;
        }

        internal static void TryCaptureMaterialFromSkeleton(Component skeleton)
        {
            if (skeleton == null)
            {
                return;
            }
            if (_cachedGameSpineMaterial != null && _cachedGameSpineMaterial.shader != null)
            {
                return;
            }
            try
            {
                MeshRenderer mr = skeleton.GetComponent<MeshRenderer>();
                if (mr != null && mr.sharedMaterial != null)
                {
                    RegisterGameSpineMaterial(mr.sharedMaterial);
                    if (_cachedGameSpineMaterial != null)
                    {
                        return;
                    }
                }
                SkeletonRenderer sr = skeleton as SkeletonRenderer;
                if (sr != null && sr.skeletonDataAsset != null &&
                    sr.skeletonDataAsset.atlasAssets != null &&
                    sr.skeletonDataAsset.atlasAssets.Length > 0 &&
                    sr.skeletonDataAsset.atlasAssets[0] != null)
                {
                    RegisterGameSpineMaterial(sr.skeletonDataAsset.atlasAssets[0].PrimaryMaterial);
                }
            }
            catch
            {
            }
        }

        internal static void RegisterGameSpineMaterial(Material candidate)
        {
            if (candidate == null || candidate.shader == null || _cachedGameSpineMaterial != null)
            {
                return;
            }
            bool isSpineMat =
                candidate.shader.name.IndexOf("Spine", StringComparison.OrdinalIgnoreCase) >= 0 ||
                candidate.HasProperty("_StraightAlphaInput");
            if (!isSpineMat)
            {
                return;
            }
            Material clone = new Material(candidate);
            clone.name = "BazaarSpineTrigger/cached_game_spine_template";
            clone.mainTexture = null;
            SpineAnimationHelper.KeepAlive(clone);
            _cachedGameSpineMaterial = clone;
            if (Plugin.Log != null)
            {
                Plugin.Log.LogInfo(
                    "Captured native game Spine material template for LiveSpinePortrait: shader=" +
                    clone.shader.name);
            }
        }

        internal static Material CreateDisplayMaterial(SpriteRenderer hostSr, RenderTexture rt, string prefix)
        {
            // Prefer Spine PMA material (Blend One OneMinusSrcAlpha, Cull Off, ZWrite Off, StencilComp=Always)
            // because our offscreen RT holds Premultiplied Alpha RGB directly from Spine rendering!
            Material mat = CreateSpineTemplateMaterial(true);
            if (mat != null)
            {
                mat.name = "BazaarSpineTrigger/live_display_mat_" + prefix;
                mat.mainTexture = rt;
                if (mat.HasProperty("_BaseMap"))
                {
                    mat.SetTexture("_BaseMap", rt);
                }
                if (mat.HasProperty("_StencilComp"))
                {
                    mat.SetFloat("_StencilComp", (float)CompareFunction.Always);
                }
                mat.renderQueue = (int)RenderQueue.Transparent;
                return mat;
            }

            // Fallback: clone host SpriteRenderer material (Universal Render Pipeline/Unlit)
            if (hostSr != null && hostSr.sharedMaterial != null)
            {
                Material fallback = new Material(hostSr.sharedMaterial);
                fallback.name = "BazaarSpineTrigger/live_display_fallback_" + prefix;
                fallback.mainTexture = rt;
                if (fallback.HasProperty("_BaseMap"))
                {
                    fallback.SetTexture("_BaseMap", rt);
                }
                if (fallback.HasProperty("_BaseColor"))
                {
                    fallback.SetColor("_BaseColor", Color.white);
                }
                if (fallback.HasProperty("_SrcBlend"))
                {
                    fallback.SetInt("_SrcBlend", (int)UnityEngine.Rendering.BlendMode.One);
                }
                if (fallback.HasProperty("_DstBlend"))
                {
                    fallback.SetInt("_DstBlend", (int)UnityEngine.Rendering.BlendMode.OneMinusSrcAlpha);
                }
                if (fallback.HasProperty("_ZWrite"))
                {
                    fallback.SetInt("_ZWrite", 0);
                }
                if (fallback.HasProperty("_Cull"))
                {
                    fallback.SetInt("_Cull", (int)CullMode.Off);
                }
                fallback.renderQueue = (int)RenderQueue.Transparent;
                return fallback;
            }
            return null;
        }

        public static bool AttachToSpriteRenderer(string skinAssetName, SpriteRenderer sr)
        {
            if (sr == null || sr.sprite == null || string.IsNullOrEmpty(skinAssetName))
            {
                return false;
            }
            if (AnimatedPortraitHelper.IsOpponentTransform(sr.transform))
            {
                return false;
            }
            LivePortraitRule rule;
            if (!TriggerConfig.TryGetLivePortrait(skinAssetName, out rule))
            {
                return false;
            }
            string prefix = TriggerConfig.NormalizeSkinPrefix(skinAssetName);
            LiveSpinePortraitAsset asset = GetOrLoadAsset(prefix, rule);
            if (asset == null)
            {
                return false;
            }

            LiveSpinePortraitDriver drv = sr.GetComponent<LiveSpinePortraitDriver>();
            if (drv != null && drv.IsHealthy &&
                string.Equals(drv.Prefix, prefix, StringComparison.OrdinalIgnoreCase))
            {
                return true;
            }
            if (drv == null)
            {
                drv = sr.gameObject.AddComponent<LiveSpinePortraitDriver>();
            }
            if (!drv.Configure(sr, sr.sprite, skinAssetName, prefix, rule, asset))
            {
                UnityEngine.Object.Destroy(drv);
                return false;
            }
            return true;
        }

        public static void ReapplyAllLive()
        {
            for (int i = LiveSpinePortraitDriver.ActiveDrivers.Count - 1; i >= 0; i--)
            {
                LiveSpinePortraitDriver drv = LiveSpinePortraitDriver.ActiveDrivers[i];
                if (drv == null)
                {
                    LiveSpinePortraitDriver.ActiveDrivers.RemoveAt(i);
                    continue;
                }
                drv.ReapplyFromConfig();
            }
        }

        public static void ClearAll()
        {
            for (int i = LiveSpinePortraitDriver.ActiveDrivers.Count - 1; i >= 0; i--)
            {
                LiveSpinePortraitDriver drv = LiveSpinePortraitDriver.ActiveDrivers[i];
                if (drv != null)
                {
                    UnityEngine.Object.Destroy(drv);
                }
            }
            LiveSpinePortraitDriver.ActiveDrivers.Clear();

            foreach (LiveSpinePortraitAsset asset in CachedAssets.Values)
            {
                if (asset != null)
                {
                    asset.DisposeResources();
                }
            }
            CachedAssets.Clear();

            lock (PreloadSync)
            {
                PreloadedFiles.Clear();
            }

            if (_cachedGameSpineMaterial != null)
            {
                UnityEngine.Object.Destroy(_cachedGameSpineMaterial);
                _cachedGameSpineMaterial = null;
            }
        }

        internal static LiveSpinePortraitAsset GetOrLoadAsset(string prefix, LivePortraitRule rule)
        {
            if (string.IsNullOrEmpty(rule.SkelDir) || !Directory.Exists(rule.SkelDir))
            {
                string warnKey = "dir|" + prefix + "|" + (rule.SkelDir ?? string.Empty);
                if (Plugin.Log != null && LoggedWarnings.Add(warnKey))
                {
                    Plugin.Log.LogWarning(
                        "LiveSpinePortrait animation dir missing for " + prefix + ": " +
                        (rule.SkelDir ?? "<empty>"));
                }
                return null;
            }

            string atlasPath = FindFirstFile(rule.SkelDir, "skeleton.atlas", "*.atlas", "*.atlas.txt");
            string jsonPath = FindFirstFile(rule.SkelDir, "skeleton.json", "*.json");
            if (string.IsNullOrEmpty(atlasPath) || string.IsNullOrEmpty(jsonPath))
            {
                string warnKey = "files|" + prefix + "|" + rule.SkelDir;
                if (Plugin.Log != null && LoggedWarnings.Add(warnKey))
                {
                    Plugin.Log.LogWarning(
                        "LiveSpinePortrait missing skeleton.json or .atlas in " + rule.SkelDir);
                }
                return null;
            }

            DateTime writeUtc;
            try
            {
                writeUtc = File.GetLastWriteTimeUtc(jsonPath);
            }
            catch
            {
                return null;
            }

            string cacheKey = rule.SkelDir.Trim().ToLowerInvariant();
            LiveSpinePortraitAsset cached;
            if (CachedAssets.TryGetValue(cacheKey, out cached))
            {
                if (cached != null && cached.IsAlive() && cached.SkelWriteUtc == writeUtc)
                {
                    cached.Touch();
                    return cached;
                }
                CachedAssets.Remove(cacheKey);
                if (cached != null)
                {
                    cached.DisposeResources();
                }
            }

            List<UnityEngine.Object> owned = new List<UnityEngine.Object>();
            try
            {
                PreloadedLiveFiles preloaded = TryConsumePreloadedFiles(
                    cacheKey,
                    atlasPath,
                    jsonPath,
                    writeUtc);
                bool fromPreheat = preloaded != null;

                string atlasContent = fromPreheat ? preloaded.AtlasContent : File.ReadAllText(atlasPath);
                List<string> pageFiles = fromPreheat
                    ? preloaded.PageFiles
                    : ParseAtlasPageFiles(atlasContent, rule.SkelDir);
                if (pageFiles.Count == 0)
                {
                    if (Plugin.Log != null)
                    {
                        Plugin.Log.LogWarning(
                            "LiveSpinePortrait found no PNG atlas pages for " + prefix + " in " + rule.SkelDir);
                    }
                    return null;
                }

                Texture2D[] textures = new Texture2D[pageFiles.Count];
                for (int i = 0; i < pageFiles.Count; i++)
                {
                    string pngPath = pageFiles[i];
                    byte[] pngBytes = fromPreheat ? preloaded.PageBytes[i] : File.ReadAllBytes(pngPath);
                    Texture2D tex = new Texture2D(2, 2, TextureFormat.RGBA32, false);
                    tex.name = Path.GetFileNameWithoutExtension(pngPath);
                    if (!SpineAnimationHelper.LoadImageIntoTexture(tex, pngBytes, true))
                    {
                        UnityEngine.Object.Destroy(tex);
                        DisposeList(owned);
                        return null;
                    }
                    tex.wrapMode = TextureWrapMode.Clamp;
                    tex.filterMode = FilterMode.Bilinear;
                    SpineAnimationHelper.KeepAlive(tex);
                    owned.Add(tex);
                    textures[i] = tex;
                }

                bool isPmaAtlas = atlasContent.IndexOf("pma:true", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    atlasContent.IndexOf("pma: true", StringComparison.OrdinalIgnoreCase) >= 0;
                Material matInstance = CreateSpineTemplateMaterial(isPmaAtlas);
                if (matInstance == null)
                {
                    if (Plugin.Log != null)
                    {
                        Plugin.Log.LogWarning("LiveSpinePortrait could not locate a Spine material/shader.");
                    }
                    DisposeList(owned);
                    return null;
                }
                matInstance.name = "BazaarSpineTrigger/live_mat_" + prefix;
                SpineAnimationHelper.KeepAlive(matInstance);
                owned.Add(matInstance);

                TextAsset atlasTextAsset = new TextAsset(atlasContent);
                atlasTextAsset.name = Path.GetFileName(atlasPath);
                SpineAnimationHelper.KeepAlive(atlasTextAsset);
                owned.Add(atlasTextAsset);

                SpineAtlasAsset atlasAsset = SpineAtlasAsset.CreateRuntimeInstance(
                    atlasTextAsset,
                    textures,
                    matInstance,
                    true);
                if (atlasAsset == null)
                {
                    DisposeList(owned);
                    return null;
                }
                SpineAnimationHelper.KeepAlive(atlasAsset);
                owned.Add(atlasAsset);
                if (atlasAsset.materials != null)
                {
                    for (int i = 0; i < atlasAsset.materials.Length; i++)
                    {
                        if (atlasAsset.materials[i] != null)
                        {
                            SpineAnimationHelper.KeepAlive(atlasAsset.materials[i]);
                            owned.Add(atlasAsset.materials[i]);
                        }
                    }
                }

                string skelJson = fromPreheat ? preloaded.JsonContent : File.ReadAllText(jsonPath);
                TextAsset skelTextAsset = new TextAsset(skelJson);
                skelTextAsset.name = Path.GetFileName(jsonPath);
                SpineAnimationHelper.KeepAlive(skelTextAsset);
                owned.Add(skelTextAsset);

                SkeletonDataAsset sda = SkeletonDataAsset.CreateRuntimeInstance(
                    skelTextAsset,
                    atlasAsset,
                    true,
                    LiveDataScale);
                if (sda == null || sda.GetSkeletonData(true) == null)
                {
                    DisposeList(owned);
                    return null;
                }
                sda.name = "LivePortrait_" + prefix;
                SpineAnimationHelper.KeepAlive(sda);
                owned.Add(sda);

                LiveSpinePortraitAsset asset = new LiveSpinePortraitAsset();
                asset.CacheKey = cacheKey;
                asset.SkelDir = rule.SkelDir;
                asset.SkelWriteUtc = writeUtc;
                asset.DataAsset = sda;
                asset.PrimaryShader = matInstance.shader;
                asset.OwnedObjects = owned;
                asset.Touch();

                CachedAssets[cacheKey] = asset;
                EvictOldestIfNeeded(cacheKey);

                if (Plugin.Log != null)
                {
                    SkeletonData sd = sda.GetSkeletonData(true);
                    Plugin.Log.LogInfo(string.Format(
                        CultureInfo.InvariantCulture,
                        "Loaded LiveSpinePortrait asset for {0}: pages={1} ({2}x{3}), bones={4}, slots={5}, anims={6}, shader={7}, preheat={8}",
                        prefix,
                        textures.Length,
                        textures[0].width,
                        textures[0].height,
                        sd != null ? sd.Bones.Count : 0,
                        sd != null ? sd.Slots.Count : 0,
                        sd != null ? sd.Animations.Count : 0,
                        asset.PrimaryShader != null ? asset.PrimaryShader.name : "<null>",
                        fromPreheat));
                }
                return asset;
            }
            catch (Exception ex)
            {
                DisposeList(owned);
                if (Plugin.Log != null)
                {
                    Plugin.Log.LogWarning(
                        "Failed loading LiveSpinePortrait asset for " + prefix + ": " + ex.Message);
                }
                return null;
            }
        }

        private static void EvictOldestIfNeeded(string keepKey)
        {
            while (CachedAssets.Count > MaxCachedLiveAssets)
            {
                string oldestKey = null;
                long oldestTick = long.MaxValue;
                foreach (KeyValuePair<string, LiveSpinePortraitAsset> kv in CachedAssets)
                {
                    if (string.Equals(kv.Key, keepKey, StringComparison.OrdinalIgnoreCase))
                    {
                        continue;
                    }
                    long tick = kv.Value != null ? kv.Value.LastUsedTick : 0L;
                    if (tick < oldestTick)
                    {
                        oldestTick = tick;
                        oldestKey = kv.Key;
                    }
                }
                if (oldestKey == null)
                {
                    break;
                }
                LiveSpinePortraitAsset evicted = CachedAssets[oldestKey];
                CachedAssets.Remove(oldestKey);
                if (evicted != null)
                {
                    evicted.DisposeResources();
                }
            }
        }

        private static void NormalizeSpineMaterialProperties(Material mat, bool isPma)
        {
            if (mat == null)
            {
                return;
            }
            try
            {
                mat.color = Color.white;
                if (mat.HasProperty("_Black"))
                {
                    mat.SetColor("_Black", new Color(0f, 0f, 0f, 0f));
                }
                if (mat.HasProperty("_Alpha"))
                {
                    mat.SetFloat("_Alpha", 1f);
                }
                if (mat.HasProperty("_Fill"))
                {
                    mat.SetFloat("_Fill", 0f);
                }
                if (mat.HasProperty("_OutlineWidth"))
                {
                    mat.SetFloat("_OutlineWidth", 0f);
                }
                if (mat.HasProperty("_StraightAlphaInput"))
                {
                    mat.SetFloat("_StraightAlphaInput", isPma ? 0f : 1f);
                    if (isPma)
                    {
                        mat.DisableKeyword("_STRAIGHT_ALPHA_INPUT");
                    }
                    else
                    {
                        mat.EnableKeyword("_STRAIGHT_ALPHA_INPUT");
                    }
                }
                if (mat.HasProperty("_Cutoff"))
                {
                    mat.SetFloat("_Cutoff", 0.1f);
                }
                if (mat.HasProperty("_StencilComp"))
                {
                    mat.SetFloat("_StencilComp", (float)CompareFunction.Always);
                }
                if (mat.HasProperty("_StencilRef"))
                {
                    mat.SetFloat("_StencilRef", 0f);
                }
            }
            catch
            {
            }
        }

        private static Material CreateSpineTemplateMaterial(bool isPma)
        {
            Material result = null;

            if (!HasCachedSpineMaterial)
            {
                TryCaptureMaterialFromScene();
            }

            if (_cachedGameSpineMaterial != null && _cachedGameSpineMaterial.shader != null)
            {
                result = new Material(_cachedGameSpineMaterial);
            }

            if (result == null)
            {
                try
                {
                    UnityEngine.Object[] allMats = Resources.FindObjectsOfTypeAll(typeof(Material));
                    if (allMats != null)
                    {
                        for (int i = 0; i < allMats.Length; i++)
                        {
                            Material m = allMats[i] as Material;
                            if (m == null || m.shader == null)
                            {
                                continue;
                            }
                            bool isSpine =
                                m.shader.name.IndexOf("Spine", StringComparison.OrdinalIgnoreCase) >= 0 ||
                                m.HasProperty("_StraightAlphaInput");
                            if (isSpine)
                            {
                                RegisterGameSpineMaterial(m);
                                result = new Material(m);
                                break;
                            }
                        }
                    }
                }
                catch
                {
                }
            }

            if (result == null)
            {
                try
                {
                    UnityEngine.Object[] allShaders = Resources.FindObjectsOfTypeAll(typeof(Shader));
                    if (allShaders != null)
                    {
                        for (int i = 0; i < allShaders.Length; i++)
                        {
                            Shader sh = allShaders[i] as Shader;
                            if (sh != null && !string.IsNullOrEmpty(sh.name) &&
                                sh.name.IndexOf("Spine/Skeleton", StringComparison.OrdinalIgnoreCase) >= 0)
                            {
                                result = new Material(sh);
                                RegisterGameSpineMaterial(result);
                                break;
                            }
                        }
                    }
                }
                catch
                {
                }
            }

            if (result == null)
            {
                string[] shaderNames =
                {
                    "Spine/Skeleton",
                    "Universal Render Pipeline/Spine/Skeleton",
                    "Spine/Skeleton Tint",
                    "Sprites/Default"
                };
                for (int i = 0; i < shaderNames.Length; i++)
                {
                    Shader sh = Shader.Find(shaderNames[i]);
                    if (sh != null)
                    {
                        result = new Material(sh);
                        break;
                    }
                }
            }

            if (result != null)
            {
                NormalizeSpineMaterialProperties(result, isPma);
            }
            return result;
        }

        private static string FindFirstFile(string dir, string preferredName, params string[] patterns)
        {
            string preferred = Path.Combine(dir, preferredName);
            if (File.Exists(preferred))
            {
                return preferred;
            }
            for (int i = 0; i < patterns.Length; i++)
            {
                string[] files = Directory.GetFiles(dir, patterns[i]);
                if (files != null && files.Length > 0)
                {
                    Array.Sort(files, StringComparer.OrdinalIgnoreCase);
                    return files[0];
                }
            }
            return null;
        }

        private static List<string> ParseAtlasPageFiles(string atlasContent, string dir)
        {
            List<string> result = new List<string>();
            HashSet<string> seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            using (StringReader sr = new StringReader(atlasContent))
            {
                string line;
                while ((line = sr.ReadLine()) != null)
                {
                    string trimmed = line.Trim();
                    if (trimmed.Length == 0 || trimmed.IndexOf(':') >= 0)
                    {
                        continue;
                    }
                    if (trimmed.EndsWith(".png", StringComparison.OrdinalIgnoreCase) ||
                        trimmed.EndsWith(".jpg", StringComparison.OrdinalIgnoreCase) ||
                        trimmed.EndsWith(".jpeg", StringComparison.OrdinalIgnoreCase))
                    {
                        string candidate = Path.Combine(dir, trimmed);
                        if (!File.Exists(candidate))
                        {
                            candidate = Path.Combine(dir, Path.GetFileName(trimmed));
                        }
                        if (File.Exists(candidate) && seen.Add(candidate))
                        {
                            result.Add(candidate);
                        }
                    }
                }
            }
            if (result.Count == 0)
            {
                string fallback = FindFirstFile(dir, "skeleton.png", "*.png");
                if (!string.IsNullOrEmpty(fallback))
                {
                    result.Add(fallback);
                }
            }
            return result;
        }

        private static void DisposeList(List<UnityEngine.Object> list)
        {
            if (list == null)
            {
                return;
            }
            for (int i = 0; i < list.Count; i++)
            {
                if (list[i] != null)
                {
                    UnityEngine.Object.Destroy(list[i]);
                }
            }
            list.Clear();
        }
    }
}
