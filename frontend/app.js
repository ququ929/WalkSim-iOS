/* WalkSim-iOS — Pure-USB Static Browser Client (Leaflet + OpenStreetMap)
 *
 * Strictly adheres to WalkSim-iOS backend REST & WebSocket contracts:
 * - Pure USB mode with mandatory Windows administrator privilege check.
 * - Zero device auto-reconnect (WS reconnects only the local UI channel).
 * - Origin geolocation accuracy <= 200m guard (rejects > 200m without overwriting).
 * - Locked state disables all coordinate inputs; movement is exclusively
 *   keyboard 8-way, map-click straight-line walking, or finite multi-point
 *   waypoint routes (single-pass or single round-trip; zero infinite loops).
 * - Loading/starting saved routes NEVER teleports (> 500m approach triggers
 *   explicit confirmation modal). Saved routes live exclusively in browser
 *   localStorage (never written to project files).
 * - Restore real GPS enforces > 150m double-confirmation dialog.
 */

(() => {
  "use strict";

  // ── Constants & Runtime State ────────────────────────────

  const DEFAULT_MAP_CENTER = [25.033964, 121.564468];
  const DEFAULT_MAP_ZOOM = 15;
  const ROUTES_STORAGE_KEY = "walksim_ios_saved_routes_v1";
  const EARTH_RADIUS_M = 6371000;

  const systemInfo = {
    app_name: "WalkSim-iOS",
    is_admin: false,
    requires_admin: false,
    platform: "unknown",
    host: "127.0.0.1",
    port: 8000,
    max_speed_kmh: 18.0,
    min_speed_kmh: 1.0,
    default_speed_kmh: 18.0,
    restore_confirm_distance_m: 150.0,
    geo_accuracy_max_m: 200.0,
    waypoint_pass_radius_m: 2.5,
    waypoint_far_start_confirm_m: 500.0,
  };

  let sessionStatus = {
    state: "unlocked",
    locked: false,
    udid: null,
    device_name: null,
    connection_type: null,
    start_position: null,
    current_position: null,
    target_position: null,
    waypoints: [],
    waypoint_index: 0,
    waypoint_total: 0,
    waypoint_round_trip: false,
    waypoint_remaining_m: null,
    target_speed_kmh: 18.0,
    current_speed_kmh: 0.0,
    bearing_deg: null,
    distance_from_start_m: 0.0,
    distance_to_target_m: null,
    last_error: null,
    saved_state: null,
  };

  let discoveredDevices = [];
  let isLockingInFlight = false;

  // Map click mode: "single" (single-point target walk) | "waypoints" (multi-point route)
  let mapInteractionMode = "single";
  let plannedWaypoints = [];
  let savedRoutes = [];

  // WebSocket UI channel state (local browser <-> FastAPI only; never auto-reconnects iOS)
  let ws = null;
  let wsReconnectTimer = null;
  let wsReconnectAttempt = 0;
  let wsPingTimer = null;

  // Map & Leaflet layers
  let map = null;
  let previewMarker = null;
  let previewAccuracyCircle = null;
  let startMarker = null;
  let currentMarker = null;
  let targetMarker = null;
  let targetPolyline = null;
  let waypointLayerGroup = null;
  let followPosition = true;
  let hasCenteredInitialPosition = false;
  let pendingTargetUntil = 0;

  // Keyboard 8-way state
  const pressedDirs = new Set();
  let lastSentKeyboardBearing = null;

  // Speed slider sync state
  let isAdjustingSpeed = false;
  let speedThrottleTimer = null;

  // Modal state
  let isRestoreModalOpen = false;
  let isWaypointModalOpen = false;
  let isDisconnectSafetyModalOpen = false;
  let pendingDisconnectUdid = null;
  let lastFocusedBeforeModal = null;

  // ── DOM References ───────────────────────────────────────

  const dom = {
    badgeWs: document.getElementById("badge-ws"),
    badgeSession: document.getElementById("badge-session"),
    badgePrivilege: document.getElementById("badge-privilege"),
    btnOpenLog: document.getElementById("btn-open-log"),

    badgeDeviceConn: document.getElementById("badge-device-conn"),
    adminWarningBanner: document.getElementById("admin-warning-banner"),
    connectedDeviceBox: document.getElementById("connected-device-box"),
    connectedDeviceName: document.getElementById("connected-device-name"),
    connectedDeviceType: document.getElementById("connected-device-type"),
    connectedDeviceUdid: document.getElementById("connected-device-udid"),
    btnDisconnectActive: document.getElementById("btn-disconnect-active"),

    ddiBanner: document.getElementById("ddi-banner"),
    disconnectBanner: document.getElementById("disconnect-banner"),

    deviceDiscoveryPanel: document.getElementById("device-discovery-panel"),
    btnRefreshDevices: document.getElementById("btn-refresh-devices"),
    deviceList: document.getElementById("device-list"),

    badgeLockState: document.getElementById("badge-lock-state"),
    originUnlockedView: document.getElementById("origin-unlocked-view"),
    originLockedView: document.getElementById("origin-locked-view"),
    btnDetectGeo: document.getElementById("btn-detect-geo"),
    btnLoadSaved: document.getElementById("btn-load-saved"),
    geoStatusBox: document.getElementById("geo-status-box"),
    savedStateHint: document.getElementById("saved-state-hint"),
    inputStartLat: document.getElementById("input-start-lat"),
    inputStartLng: document.getElementById("input-start-lng"),
    btnLockStart: document.getElementById("btn-lock-start"),
    lockPrereqHint: document.getElementById("lock-prereq-hint"),
    lockedStartCoords: document.getElementById("locked-start-coords"),
    lockedDistStart: document.getElementById("locked-dist-start"),

    badgeSpeedCap: document.getElementById("badge-speed-cap"),
    sliderSpeed: document.getElementById("slider-speed"),
    speedValueKmh: document.getElementById("speed-value-kmh"),
    speedValueMps: document.getElementById("speed-value-mps"),
    speedHint: document.getElementById("speed-hint"),

    keyN: document.getElementById("key-n"),
    keyS: document.getElementById("key-s"),
    keyW: document.getElementById("key-w"),
    keyE: document.getElementById("key-e"),

    btnPause: document.getElementById("btn-pause"),
    btnRestore: document.getElementById("btn-restore"),

    badgeSavedCount: document.getElementById("badge-saved-count"),
    inputRouteName: document.getElementById("input-route-name"),
    btnSaveRoute: document.getElementById("btn-save-route"),
    btnExportRoutes: document.getElementById("btn-export-routes"),
    btnImportRoutes: document.getElementById("btn-import-routes"),
    fileImportRoutes: document.getElementById("file-import-routes"),
    savedRouteList: document.getElementById("saved-route-list"),

    btnClearEvents: document.getElementById("btn-clear-events"),
    eventLogList: document.getElementById("event-log-list"),

    telemetryPos: document.getElementById("telemetry-pos"),
    telemetrySpeed: document.getElementById("telemetry-speed"),
    telemetryBearing: document.getElementById("telemetry-bearing"),
    telemetryDistStart: document.getElementById("telemetry-dist-start"),
    telemetryDistTarget: document.getElementById("telemetry-dist-target"),

    btnModeSingle: document.getElementById("btn-mode-single"),
    btnModeWaypoints: document.getElementById("btn-mode-waypoints"),
    waypointToolbarControls: document.getElementById("waypoint-toolbar-controls"),
    wpStatCount: document.getElementById("wp-stat-count"),
    wpStatDistance: document.getElementById("wp-stat-distance"),
    wpStatEta: document.getElementById("wp-stat-eta"),
    chkWpRoundTrip: document.getElementById("chk-wp-roundtrip"),
    btnWpUndo: document.getElementById("btn-wp-undo"),
    btnWpClear: document.getElementById("btn-wp-clear"),
    btnWpStart: document.getElementById("btn-wp-start"),

    mapEl: document.getElementById("map"),
    mapModeHint: document.getElementById("map-mode-hint"),
    btnFollowPos: document.getElementById("btn-follow-pos"),
    btnCenterPos: document.getElementById("btn-center-pos"),

    toastContainer: document.getElementById("toast-container"),

    restoreModalBackdrop: document.getElementById("restore-modal-backdrop"),
    restoreModalDistance: document.getElementById("restore-modal-distance"),
    restoreModalMessage: document.getElementById("restore-modal-message"),
    btnRestoreCancel: document.getElementById("btn-restore-cancel"),
    btnRestoreConfirm: document.getElementById("btn-restore-confirm"),

    waypointModalBackdrop: document.getElementById("waypoint-modal-backdrop"),
    waypointModalDistance: document.getElementById("waypoint-modal-distance"),
    waypointModalMessage: document.getElementById("waypoint-modal-message"),
    btnWaypointCancel: document.getElementById("btn-waypoint-cancel"),
    btnWaypointConfirm: document.getElementById("btn-waypoint-confirm"),

    disconnectSafetyModalBackdrop: document.getElementById("disconnect-safety-modal-backdrop"),
    disconnectSafetyModalTitle: document.getElementById("disconnect-safety-modal-title"),
    disconnectSafetyModalDistance: document.getElementById("disconnect-safety-modal-distance"),
    disconnectSafetyModalMessage: document.getElementById("disconnect-safety-modal-message"),
    btnDisconnectSafetyCancel: document.getElementById("btn-disconnect-safety-cancel"),
    btnDisconnectSafetyConfirm: document.getElementById("btn-disconnect-safety-confirm"),
  };

  // ── Formatting & Geodesic Helpers ────────────────────────

  function nowTimeLabel() {
    const d = new Date();
    return d.toLocaleTimeString("zh-TW", { hour12: false });
  }

  function haversineMeters(lat1, lng1, lat2, lng2) {
    const toRad = Math.PI / 180;
    const phi1 = lat1 * toRad;
    const phi2 = lat2 * toRad;
    const dPhi = (lat2 - lat1) * toRad;
    const dLambda = (lng2 - lng1) * toRad;
    const a =
      Math.sin(dPhi / 2) * Math.sin(dPhi / 2) +
      Math.cos(phi1) * Math.cos(phi2) * Math.sin(dLambda / 2) * Math.sin(dLambda / 2);
    const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
    return EARTH_RADIUS_M * c;
  }

  function formatCoordPair(coord) {
    if (!coord || typeof coord.lat !== "number" || typeof coord.lng !== "number") {
      return "—";
    }
    return `${coord.lat.toFixed(6)}, ${coord.lng.toFixed(6)}`;
  }

  function formatDistance(meters) {
    if (meters === null || meters === undefined || !Number.isFinite(meters)) {
      return "—";
    }
    if (meters >= 1000) {
      return `${(meters / 1000).toFixed(2)} km`;
    }
    return `${Math.round(meters)} m`;
  }

  function formatDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) {
      return "0 秒";
    }
    const totalSec = Math.round(seconds);
    if (totalSec < 60) {
      return `約 ${totalSec} 秒`;
    }
    const mins = Math.floor(totalSec / 60);
    const secs = totalSec % 60;
    if (mins < 60) {
      return secs > 0 ? `約 ${mins} 分 ${secs} 秒` : `約 ${mins} 分`;
    }
    const hrs = Math.floor(mins / 60);
    const remMins = mins % 60;
    return remMins > 0 ? `約 ${hrs} 小時 ${remMins} 分` : `約 ${hrs} 小時`;
  }

  function formatBearing(deg) {
    if (deg === null || deg === undefined || !Number.isFinite(deg)) {
      return "—";
    }
    const normalized = ((deg % 360) + 360) % 360;
    const labels = ["北", "東北", "東", "東南", "南", "西南", "西", "西北"];
    const idx = Math.round(normalized / 45) % 8;
    return `${Math.round(normalized)}° ${labels[idx]}`;
  }

  function formatStateLabel(state) {
    const mapLabels = {
      unlocked: "未鎖定",
      locked_idle: "已鎖定・待命",
      walking_keyboard: "鍵盤步行中",
      walking_target: "單點步行中",
      walking_waypoints: "多點路徑步行中",
      stopping: "平滑減速中",
      disconnected: "連線已中斷",
    };
    return mapLabels[state] || state || "未知";
  }

  function formatStatePillClass(state) {
    switch (state) {
      case "locked_idle":
        return "pill pill-info";
      case "walking_keyboard":
      case "walking_target":
      case "walking_waypoints":
        return "pill pill-success";
      case "stopping":
        return "pill pill-warning";
      case "disconnected":
        return "pill pill-danger";
      default:
        return "pill pill-neutral";
    }
  }

  function shortenUdid(udid) {
    if (!udid) return "—";
    if (udid.length <= 18) return udid;
    return `${udid.slice(0, 8)}…${udid.slice(-8)}`;
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = String(text ?? "");
    return div.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function extractApiError(payload, fallback) {
    if (!payload) return fallback;
    const detail = payload.detail !== undefined ? payload.detail : payload;
    if (typeof detail === "string" && detail.trim()) {
      return detail;
    }
    if (Array.isArray(detail) && detail.length > 0) {
      return detail
        .map((item) => {
          const loc = Array.isArray(item.loc) ? item.loc.slice(-1)[0] : "";
          return loc ? `${loc}: ${item.msg}` : item.msg || JSON.stringify(item);
        })
        .join("；");
    }
    if (detail && typeof detail === "object") {
      if (typeof detail.message === "string" && detail.message.trim()) {
        return detail.message;
      }
      if (typeof detail.error === "string" && detail.error.trim()) {
        return detail.error;
      }
      if (typeof detail.code === "string" && detail.code.trim()) {
        return detail.code;
      }
    }
    return fallback;
  }

  async function apiRequest(path, options = {}) {
    const fetchOpts = {
      method: options.method || "GET",
      headers: {
        Accept: "application/json",
        ...(options.body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...(options.headers || {}),
      },
      ...(options.body !== undefined ? { body: JSON.stringify(options.body) } : {}),
    };

    const res = await fetch(path, fetchOpts);
    let data = null;
    const contentType = res.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      try {
        data = await res.json();
      } catch (_) {
        data = null;
      }
    } else {
      const txt = await res.text().catch(() => "");
      data = txt ? { detail: txt } : null;
    }

    if (!res.ok) {
      const err = new Error(extractApiError(data, `請求失敗（HTTP ${res.status}）`));
      err.status = res.status;
      err.payload = data;
      err.code = data && data.detail && typeof data.detail === "object" ? data.detail.code : null;
      throw err;
    }
    return data;
  }

  function isBlockedByAdminPrivilege() {
    return systemInfo.platform === "win32" && !systemInfo.is_admin;
  }

  function hasConnectedDevice() {
    return Boolean(sessionStatus.udid) && sessionStatus.state !== "disconnected";
  }

  // ── Notifications & Event Log ────────────────────────────

  function showToast(message, level = "info", durationMs = 4200) {
    const toast = document.createElement("div");
    toast.className = `toast toast-${level}`;
    toast.setAttribute("role", level === "danger" ? "alert" : "status");
    toast.textContent = message;
    dom.toastContainer.appendChild(toast);

    window.setTimeout(() => {
      toast.remove();
    }, durationMs);
  }

  function addEventLog(message, level = "info") {
    const li = document.createElement("li");
    li.className = `event-item event-${level}`;

    const timeSpan = document.createElement("span");
    timeSpan.className = "event-time";
    timeSpan.textContent = nowTimeLabel();

    const msgSpan = document.createElement("span");
    msgSpan.className = "event-msg";
    msgSpan.textContent = message;

    li.appendChild(timeSpan);
    li.appendChild(msgSpan);

    dom.eventLogList.prepend(li);
    while (dom.eventLogList.children.length > 60) {
      dom.eventLogList.lastElementChild.remove();
    }
  }

  function setBanner(el, level, htmlContent) {
    if (!htmlContent) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    el.className = `alert alert-${level}`;
    el.innerHTML = htmlContent;
  }

  // ── Leaflet Map Initialization & Rendering ───────────────

  function initMap() {
    if (typeof window.L === "undefined") {
      dom.mapEl.innerHTML =
        '<div style="padding:24px;text-align:center;color:#334155;">' +
        "無法載入 Leaflet 地圖元件（請確認網路連線可存取 unpkg.com CDN）。</div>";
      addEventLog("Leaflet 地圖函式庫未載入，請檢查網路連線。", "warning");
      return;
    }

    map = window.L.map(dom.mapEl, {
      center: DEFAULT_MAP_CENTER,
      zoom: DEFAULT_MAP_ZOOM,
      zoomControl: true,
    });

    window.L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution:
        '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors',
    }).addTo(map);

    waypointLayerGroup = window.L.layerGroup().addTo(map);

    map.on("dragstart", () => {
      if (followPosition) {
        setFollowPosition(false);
      }
    });

    map.on("click", (ev) => {
      handleMapClick(ev.latlng.lat, ev.latlng.lng);
    });
  }

  function setFollowPosition(enabled) {
    followPosition = Boolean(enabled);
    dom.btnFollowPos.classList.toggle("active", followPosition);
    dom.btnFollowPos.setAttribute("aria-pressed", String(followPosition));
    dom.btnFollowPos.textContent = followPosition ? "跟隨位置：開" : "跟隨位置：關";
  }

  function makeCurrentDivIcon(bearing) {
    const hasHeading = bearing !== null && bearing !== undefined && Number.isFinite(bearing);
    const arrowHtml = hasHeading
      ? `<div class="marker-current-arrow" style="transform: rotate(${Math.round(bearing)}deg);"></div>`
      : "";
    return window.L.divIcon({
      className: "",
      html: `<div class="marker-current-wrap">${arrowHtml}<div class="marker-current-core"></div></div>`,
      iconSize: [30, 30],
      iconAnchor: [15, 15],
    });
  }

  function clearPreviewVisuals() {
    if (!map) return;
    if (previewMarker) {
      map.removeLayer(previewMarker);
      previewMarker = null;
    }
    if (previewAccuracyCircle) {
      map.removeLayer(previewAccuracyCircle);
      previewAccuracyCircle = null;
    }
  }

  function updatePreviewMarker(lat, lng, accuracyMeters = null, shouldPan = false) {
    if (!map || sessionStatus.locked) return;
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return;

    const icon = window.L.divIcon({
      className: "",
      html: '<div class="marker-preview"></div>',
      iconSize: [18, 18],
      iconAnchor: [9, 9],
    });

    if (!previewMarker) {
      previewMarker = window.L.marker([lat, lng], { icon, interactive: true }).addTo(map);
      previewMarker.bindTooltip("起點預覽（尚未鎖定）", { direction: "top", offset: [0, -10] });
    } else {
      previewMarker.setLatLng([lat, lng]);
    }

    if (previewAccuracyCircle) {
      map.removeLayer(previewAccuracyCircle);
      previewAccuracyCircle = null;
    }
    if (Number.isFinite(accuracyMeters) && accuracyMeters > 0) {
      previewAccuracyCircle = window.L.circle([lat, lng], {
        radius: accuracyMeters,
        color: "#005bb5",
        weight: 1.5,
        fillColor: "#005bb5",
        fillOpacity: 0.1,
      }).addTo(map);
    }

    if (shouldPan) {
      map.setView([lat, lng], Math.max(map.getZoom(), 16));
    }
  }

  function clearTargetVisuals() {
    if (!map) return;
    if (targetMarker) {
      map.removeLayer(targetMarker);
      targetMarker = null;
    }
    if (targetPolyline) {
      map.removeLayer(targetPolyline);
      targetPolyline = null;
    }
  }

  function renderTargetVisuals(currentPos, targetPos) {
    if (!map) return;
    if (!targetPos) {
      clearTargetVisuals();
      return;
    }

    const targetLatLng = [targetPos.lat, targetPos.lng];
    if (!targetMarker) {
      const icon = window.L.divIcon({
        className: "",
        html: '<div class="marker-target"></div>',
        iconSize: [18, 18],
        iconAnchor: [9, 18],
      });
      targetMarker = window.L.marker(targetLatLng, { icon }).addTo(map);
      targetMarker.bindTooltip("步行目標點", { direction: "top", offset: [0, -14] });
    } else {
      targetMarker.setLatLng(targetLatLng);
    }

    if (currentPos) {
      const lineCoords = [
        [currentPos.lat, currentPos.lng],
        targetLatLng,
      ];
      if (!targetPolyline) {
        targetPolyline = window.L.polyline(lineCoords, {
          color: "#d97706",
          weight: 3,
          opacity: 0.9,
          dashArray: "8, 8",
        }).addTo(map);
      } else {
        targetPolyline.setLatLngs(lineCoords);
      }
    }
  }

  function renderWaypointVisuals() {
    if (!map || !waypointLayerGroup) return;
    waypointLayerGroup.clearLayers();

    const isExecutingRoute =
      sessionStatus.state === "walking_waypoints" &&
      Array.isArray(sessionStatus.waypoints) &&
      sessionStatus.waypoints.length > 0;

    const points = isExecutingRoute ? sessionStatus.waypoints : plannedWaypoints;
    if (!points.length) {
      return;
    }

    const latLngs = points.map((p) => [p.lat, p.lng]);

    // Dashed approach connector from current locked position to active/first waypoint
    if (sessionStatus.locked && sessionStatus.current_position) {
      const targetIdx = isExecutingRoute
        ? Math.min(sessionStatus.waypoint_index || 0, points.length - 1)
        : 0;
      const firstTarget = points[targetIdx];
      if (firstTarget) {
        window.L.polyline(
          [
            [sessionStatus.current_position.lat, sessionStatus.current_position.lng],
            [firstTarget.lat, firstTarget.lng],
          ],
          {
            color: "#d97706",
            weight: 3,
            opacity: 0.85,
            dashArray: "6, 8",
          }
        ).addTo(waypointLayerGroup);
      }
    }

    // Main polyline connecting waypoints
    if (latLngs.length >= 2) {
      window.L.polyline(latLngs, {
        color: "#4338ca",
        weight: 3.5,
        opacity: 0.88,
      }).addTo(waypointLayerGroup);
    }

    // Numbered waypoint markers (deduplicate visual labels cleanly on round-trip)
    const activeIdx = isExecutingRoute ? (sessionStatus.waypoint_index || 0) : -1;
    points.forEach((pt, idx) => {
      let stateClass = "";
      if (isExecutingRoute) {
        if (idx < activeIdx) stateClass = " passed";
        else if (idx === activeIdx) stateClass = " active";
      }
      const icon = window.L.divIcon({
        className: "",
        html: `<div class="marker-waypoint${stateClass}">${idx + 1}</div>`,
        iconSize: [24, 24],
        iconAnchor: [12, 12],
      });
      const marker = window.L.marker([pt.lat, pt.lng], {
        icon,
        zIndexOffset: idx === activeIdx ? 150 : 80,
      }).addTo(waypointLayerGroup);
      marker.bindTooltip(`節點 ${idx + 1}（${pt.lat.toFixed(5)}, ${pt.lng.toFixed(5)}）`, {
        direction: "top",
        offset: [0, -12],
      });
    });
  }

  function clearSessionMapLayers() {
    if (!map) return;
    if (startMarker) {
      map.removeLayer(startMarker);
      startMarker = null;
    }
    if (currentMarker) {
      map.removeLayer(currentMarker);
      currentMarker = null;
    }
    clearTargetVisuals();
    hasCenteredInitialPosition = false;
    renderWaypointVisuals();
  }

  function syncMapWithStatus(status) {
    if (!map) return;

    const clickable = Boolean(status.locked) || mapInteractionMode === "waypoints";
    dom.mapEl.classList.toggle("locked-clickable", clickable);

    if (!status.locked) {
      clearSessionMapLayers();
      const parsed = readStartCoordinateInputs();
      if (parsed) {
        updatePreviewMarker(parsed.lat, parsed.lng, null, false);
      }
      renderWaypointVisuals();
      return;
    }

    clearPreviewVisuals();

    // Locked origin marker
    if (status.start_position) {
      const originLatLng = [status.start_position.lat, status.start_position.lng];
      if (!startMarker) {
        const icon = window.L.divIcon({
          className: "",
          html: '<div class="marker-origin"></div>',
          iconSize: [18, 18],
          iconAnchor: [9, 9],
        });
        startMarker = window.L.marker(originLatLng, { icon }).addTo(map);
        startMarker.bindTooltip("初始鎖定起點", { direction: "top", offset: [0, -10] });
      } else {
        startMarker.setLatLng(originLatLng);
      }
    }

    // Current position marker
    if (status.current_position) {
      const curLatLng = [status.current_position.lat, status.current_position.lng];
      const icon = makeCurrentDivIcon(status.bearing_deg);
      const speedTxt = `${Number(status.current_speed_kmh || 0).toFixed(1)} km/h`;
      const tooltipTxt = `目前位置（${speedTxt}）`;

      if (!currentMarker) {
        currentMarker = window.L.marker(curLatLng, { icon, zIndexOffset: 200 }).addTo(map);
        currentMarker.bindTooltip(tooltipTxt, { direction: "top", offset: [0, -14] });
      } else {
        currentMarker.setLatLng(curLatLng);
        currentMarker.setIcon(icon);
        currentMarker.setTooltipContent(tooltipTxt);
      }

      if (!hasCenteredInitialPosition) {
        hasCenteredInitialPosition = true;
        map.setView(curLatLng, Math.max(map.getZoom(), 16));
      } else if (followPosition) {
        map.panTo(curLatLng, { animate: true, duration: 0.25 });
      }
    }

    // Single-point target pin & dashed line (hidden when walking_waypoints since waypoint layer renders it)
    if (status.state === "walking_waypoints") {
      pendingTargetUntil = 0;
      clearTargetVisuals();
    } else if (status.target_position) {
      pendingTargetUntil = 0;
      renderTargetVisuals(status.current_position, status.target_position);
    } else if (Date.now() > pendingTargetUntil) {
      clearTargetVisuals();
    }

    renderWaypointVisuals();
  }

  // ── UI Rendering from Status Snapshot ────────────────────

  function updateSpeedDisplay(kmh) {
    const parsed = Number(kmh);
    const raw = Number.isFinite(parsed) ? parsed : systemInfo.default_speed_kmh;
    const displayVal = Math.max(0, Math.min(systemInfo.max_speed_kmh, raw));
    const sliderVal = Math.max(systemInfo.min_speed_kmh, displayVal);
    dom.speedValueKmh.textContent = displayVal.toFixed(1);
    dom.speedValueMps.textContent = `(${(displayVal / 3.6).toFixed(2)} m/s)`;
    if (!isAdjustingSpeed) {
      dom.sliderSpeed.value = sliderVal.toFixed(1);
    }
    updateWaypointToolbarState();
  }

  function updateLockButtonState() {
    if (sessionStatus.locked || isLockingInFlight) {
      return;
    }

    const adminBlocked = isBlockedByAdminPrivilege();
    const connected = hasConnectedDevice();

    if (adminBlocked) {
      dom.btnLockStart.disabled = true;
      dom.btnLockStart.textContent = "需系統管理員權限";
      dom.lockPrereqHint.textContent =
        "請先關閉程式，重新雙擊 start.bat 並於 UAC 視窗點選「是」以系統管理員身分啟動。";
      return;
    }

    if (connected) {
      dom.btnLockStart.disabled = false;
      dom.btnLockStart.textContent = "鎖定起點並開始步行";
      dom.lockPrereqHint.textContent =
        `步驟 1 已連線（${sessionStatus.device_name || "iPhone"}）；確認起點座標無誤後點擊鎖定即可開始。`;
      return;
    }

    if (discoveredDevices.length === 1) {
      const onlyDev = discoveredDevices[0];
      dom.btnLockStart.disabled = false;
      dom.btnLockStart.textContent = "連線並鎖定起點開始";
      dom.lockPrereqHint.textContent =
        `已偵測到單一 USB 裝置（${onlyDev.name || "iPhone"}）；點擊下方按鈕將自動先建立 USB 連線再鎖定起點。`;
      return;
    }

    if (discoveredDevices.length > 1) {
      dom.btnLockStart.disabled = true;
      dom.btnLockStart.textContent = "鎖定起點並開始";
      dom.lockPrereqHint.textContent =
        "偵測到多台 USB 裝置，請先於「步驟 1」清單中點選欲使用的裝置「連線」，再鎖定起點。";
      return;
    }

    dom.btnLockStart.disabled = true;
    dom.btnLockStart.textContent = "鎖定起點並開始";
    dom.lockPrereqHint.textContent =
      "尚未偵測到 USB 裝置，請接上 iPhone 傳輸線並點擊「步驟 1：刷新清單」。";
  }

  function updateMapModeHint() {
    const isLocked = Boolean(sessionStatus.locked);
    const connected = hasConnectedDevice();

    if (sessionStatus.state === "disconnected") {
      dom.mapModeHint.textContent = "USB 連線已中斷（嚴禁自動重連），請確認傳輸線後手動重新連接";
      return;
    }

    if (sessionStatus.state === "walking_waypoints") {
      const idx = Math.min((sessionStatus.waypoint_index || 0) + 1, sessionStatus.waypoint_total || 1);
      const total = sessionStatus.waypoint_total || 1;
      const modeTag = sessionStatus.waypoint_round_trip ? "原路折返" : "單次走完即停";
      dom.mapModeHint.textContent =
        `多點路徑步行中（第 ${idx}/${total} 點・${modeTag}）— 按 W/A/S/D 或 Space 立即中止接管`;
      return;
    }

    if (mapInteractionMode === "waypoints") {
      if (isLocked) {
        dom.mapModeHint.textContent =
          "多點路徑規劃模式：依序左鍵點擊地圖串接沿路節點，完成後點擊「開始執行路徑」";
      } else {
        dom.mapModeHint.textContent =
          "多點路徑預先規劃模式：可先點擊地圖串接節點並儲存，鎖定起點後即可執行";
      }
      return;
    }

    if (isLocked) {
      if (sessionStatus.state === "walking_target") {
        dom.mapModeHint.textContent = "單點步行中 — 點擊新位置更新目標，按 Space 或 WASD 立即接管";
      } else if (sessionStatus.state === "walking_keyboard") {
        dom.mapModeHint.textContent = "鍵盤操控步行中 — 放開按鍵或切頁立即平滑停止";
      } else if (sessionStatus.state === "stopping") {
        dom.mapModeHint.textContent = "平滑減速停止中…";
      } else {
        dom.mapModeHint.textContent = "已鎖定：按住 W/A/S/D（方向鍵）步行，或左鍵點擊地圖直線步行";
      }
    } else if (connected) {
      dom.mapModeHint.textContent = "USB 裝置已連線 — 請完成步驟 2 鎖定起點後開始操作地圖";
    } else {
      dom.mapModeHint.textContent = "請先連接 USB 裝置並鎖定起點（或切至多點路徑預先規劃路線）";
    }
  }

  function applyStatus(status) {
    if (!status || typeof status !== "object") return;
    sessionStatus = { ...sessionStatus, ...status };

    const isLocked = Boolean(sessionStatus.locked);
    const connected = hasConnectedDevice();

    // Header session badge
    dom.badgeSession.textContent = formatStateLabel(sessionStatus.state);
    dom.badgeSession.className = formatStatePillClass(sessionStatus.state);

    // Connected device card & discovery panel visibility
    if (connected) {
      dom.badgeDeviceConn.textContent = "已連線";
      dom.badgeDeviceConn.className = "pill pill-success";
      dom.connectedDeviceBox.classList.remove("hidden");
      dom.connectedDeviceName.textContent = sessionStatus.device_name || "iOS 裝置";
      dom.connectedDeviceType.textContent = "USB";
      dom.connectedDeviceUdid.textContent = sessionStatus.udid;
      if (dom.deviceDiscoveryPanel) {
        dom.deviceDiscoveryPanel.classList.add("hidden");
      }
    } else {
      dom.badgeDeviceConn.textContent =
        sessionStatus.state === "disconnected" ? "連線中斷" : "未連線";
      dom.badgeDeviceConn.className =
        sessionStatus.state === "disconnected" ? "pill pill-danger" : "pill pill-neutral";
      dom.connectedDeviceBox.classList.add("hidden");
      if (dom.deviceDiscoveryPanel) {
        dom.deviceDiscoveryPanel.classList.remove("hidden");
      }
    }

    // Origin unlocked vs locked read-only UI
    if (isLocked) {
      dom.badgeLockState.textContent = "已鎖定";
      dom.badgeLockState.className = "pill pill-info";
      dom.originUnlockedView.classList.add("hidden");
      dom.originLockedView.classList.remove("hidden");
      dom.lockedStartCoords.textContent = formatCoordPair(sessionStatus.start_position);
      dom.lockedDistStart.textContent = formatDistance(sessionStatus.distance_from_start_m);

      // Explicitly disable origin inputs as defense in depth
      dom.inputStartLat.disabled = true;
      dom.inputStartLng.disabled = true;
      dom.btnDetectGeo.disabled = true;
      dom.btnLoadSaved.disabled = true;
      dom.btnLockStart.disabled = true;
    } else {
      dom.badgeLockState.textContent = "未鎖定";
      dom.badgeLockState.className = "pill pill-neutral";
      dom.originUnlockedView.classList.remove("hidden");
      dom.originLockedView.classList.add("hidden");

      dom.inputStartLat.disabled = false;
      dom.inputStartLng.disabled = false;
      dom.btnDetectGeo.disabled = false;
      dom.btnLoadSaved.disabled = false;
      updateLockButtonState();
    }

    // Saved state hint when available
    if (sessionStatus.saved_state && sessionStatus.saved_state.updated_at && !isLocked) {
      const ts = new Date(sessionStatus.saved_state.updated_at);
      const tsText = Number.isNaN(ts.getTime())
        ? sessionStatus.saved_state.updated_at
        : ts.toLocaleString("zh-TW", { hour12: false });
      dom.savedStateHint.textContent =
        `上次紀錄：${Number(sessionStatus.saved_state.lat).toFixed(6)}, ` +
        `${Number(sessionStatus.saved_state.lng).toFixed(6)}（${tsText}）`;
      dom.savedStateHint.classList.remove("hidden");
    }

    // Speed display
    if (typeof sessionStatus.target_speed_kmh === "number") {
      updateSpeedDisplay(sessionStatus.target_speed_kmh);
    }

    // Two walking control buttons
    dom.btnPause.disabled = !isLocked;
    dom.btnRestore.disabled = !(isLocked || connected);

    // Telemetry strip
    dom.telemetryPos.textContent = sessionStatus.current_position
      ? formatCoordPair(sessionStatus.current_position)
      : "尚未鎖定";
    dom.telemetrySpeed.textContent = `${Number(sessionStatus.current_speed_kmh || 0).toFixed(1)} km/h`;
    dom.telemetryBearing.textContent = formatBearing(sessionStatus.bearing_deg);

    const distStart = Number(sessionStatus.distance_from_start_m || 0);
    dom.telemetryDistStart.textContent = formatDistance(distStart);
    dom.telemetryDistStart.classList.toggle(
      "metric-warn",
      isLocked && distStart > systemInfo.restore_confirm_distance_m
    );

    if (sessionStatus.state === "walking_waypoints" && sessionStatus.waypoint_total > 0) {
      const idx = Math.min((sessionStatus.waypoint_index || 0) + 1, sessionStatus.waypoint_total);
      const rem = formatDistance(sessionStatus.waypoint_remaining_m);
      dom.telemetryDistTarget.textContent = `第 ${idx}/${sessionStatus.waypoint_total} 點 · 剩 ${rem}`;
    } else if (sessionStatus.distance_to_target_m !== null && sessionStatus.distance_to_target_m !== undefined) {
      dom.telemetryDistTarget.textContent = formatDistance(sessionStatus.distance_to_target_m);
    } else {
      dom.telemetryDistTarget.textContent = "—";
    }

    updateMapModeHint();
    updateWaypointToolbarState();

    // Clear active keyboard tracking if no longer locked
    if (!isLocked && (pressedDirs.size > 0 || lastSentKeyboardBearing !== null)) {
      pressedDirs.clear();
      lastSentKeyboardBearing = null;
      updateKeycapHighlights(pressedDirs);
    }

    syncMapWithStatus(sessionStatus);
  }

  // ── System Info & Mandatory Windows Admin Gate ───────────

  async function loadSystemInfo() {
    try {
      const info = await apiRequest("/api/system/info");
      Object.assign(systemInfo, info);

      // Apply physical speed limits to slider
      dom.sliderSpeed.min = String(systemInfo.min_speed_kmh);
      dom.sliderSpeed.max = String(systemInfo.max_speed_kmh);
      dom.sliderSpeed.step = "0.5";
      dom.badgeSpeedCap.textContent = `上限 ${systemInfo.max_speed_kmh.toFixed(1)} km/h`;

      const mid = ((systemInfo.min_speed_kmh + systemInfo.max_speed_kmh) / 2).toFixed(1);
      dom.speedHint.innerHTML =
        `<span>${systemInfo.min_speed_kmh.toFixed(1)} km/h</span>` +
        `<span>${mid} km/h</span>` +
        `<span>${systemInfo.max_speed_kmh.toFixed(1)} km/h</span>`;

      updateSpeedDisplay(systemInfo.default_speed_kmh);

      if (systemInfo.platform === "win32") {
        if (systemInfo.is_admin) {
          dom.badgePrivilege.textContent = "系統管理員（已就緒）";
          dom.badgePrivilege.className = "pill pill-success";
        } else {
          dom.badgePrivilege.textContent = "非管理員（請重新提權）";
          dom.badgePrivilege.className = "pill pill-danger";
        }
      } else {
        dom.badgePrivilege.textContent = systemInfo.is_admin
          ? `${systemInfo.platform}（高權限）`
          : `${systemInfo.platform}`;
        dom.badgePrivilege.className = "pill pill-neutral";
      }

      updateAdminPrivilegeGate();
      addEventLog(
        `系統就緒（純 USB 專精版，${systemInfo.host}:${systemInfo.port}，速度上限 ${systemInfo.max_speed_kmh} km/h，誤差上限 ${systemInfo.geo_accuracy_max_m}m，還原確認 ${systemInfo.restore_confirm_distance_m}m）。`,
        "info"
      );
    } catch (err) {
      dom.badgePrivilege.textContent = "系統資訊取得失敗";
      dom.badgePrivilege.className = "pill pill-danger";
      addEventLog(`無法取得系統資訊：${err.message}`, "danger");
      showToast(`無法取得系統資訊：${err.message}`, "danger");
    }
  }

  function updateAdminPrivilegeGate() {
    const blocked = isBlockedByAdminPrivilege();
    dom.adminWarningBanner.classList.toggle("hidden", !blocked);
    if (blocked) {
      addEventLog(
        "權限警告：目前為 Windows 一般使用者權限，iOS 17+ 純 USB 連線需以系統管理員身分執行 start.bat。",
        "danger"
      );
    }
    renderDeviceList();
    updateLockButtonState();
  }

  // ── WebSocket Connection (Local UI Channel Only) ─────────

  function connectWebSocket() {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    if (wsReconnectTimer) {
      window.clearTimeout(wsReconnectTimer);
      wsReconnectTimer = null;
    }

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${protocol}//${window.location.host}/ws/status`;

    dom.badgeWs.textContent = "WS 連線中…";
    dom.badgeWs.className = "pill pill-neutral";

    try {
      ws = new WebSocket(wsUrl);
    } catch (_) {
      scheduleWsReconnect();
      return;
    }

    ws.addEventListener("open", () => {
      wsReconnectAttempt = 0;
      dom.badgeWs.textContent = "本機通道已連線";
      dom.badgeWs.className = "pill pill-success";
      startWsHeartbeat();
    });

    ws.addEventListener("message", (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_) {
        return;
      }
      handleWsEvent(msg.type, msg.data || {});
    });

    ws.addEventListener("close", () => {
      stopWsHeartbeat();
      dom.badgeWs.textContent = "本機通道重連中…";
      dom.badgeWs.className = "pill pill-warning";
      scheduleWsReconnect();
    });

    ws.addEventListener("error", () => {
      // Close event will handle UI channel backoff reconnect
    });
  }

  function startWsHeartbeat() {
    stopWsHeartbeat();
    wsPingTimer = window.setInterval(() => {
      sendWsMessage("ping");
    }, 25000);
  }

  function stopWsHeartbeat() {
    if (wsPingTimer) {
      window.clearInterval(wsPingTimer);
      wsPingTimer = null;
    }
  }

  function scheduleWsReconnect() {
    if (wsReconnectTimer) return;
    // Reconnect ONLY the local browser UI WebSocket channel; NEVER triggers iOS reconnect.
    const delays = [1500, 3000, 5000];
    const delay = delays[Math.min(wsReconnectAttempt, delays.length - 1)];
    wsReconnectAttempt += 1;
    wsReconnectTimer = window.setTimeout(() => {
      wsReconnectTimer = null;
      connectWebSocket();
    }, delay);
  }

  function sendWsMessage(type, data = undefined) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    const frame = data !== undefined ? { type, data } : { type };
    try {
      ws.send(JSON.stringify(frame));
      return true;
    } catch (_) {
      return false;
    }
  }

  function handleWsEvent(type, data) {
    switch (type) {
      case "status":
        applyStatus(data);
        break;

      case "session_locked":
        applyStatus(data);
        addEventLog(`已鎖定起點：${formatCoordPair(data.start_position)}`, "success");
        showToast("起點已鎖定，可使用鍵盤、單點點擊或多點路徑進行步行測試。", "success");
        break;

      case "session_restored":
        clearSessionMapLayers();
        addEventLog("已還原裝置真實定位並解除起點鎖定。", "success");
        showToast("已還原真實定位並中斷連線。", "success");
        refreshDeviceList();
        break;

      case "target_arrived":
        pendingTargetUntil = 0;
        clearTargetVisuals();
        applyStatus(data);
        addEventLog("已抵達單點目標（距離 < 1.5m）並平滑停止。", "success");
        showToast("已抵達目標點並平滑停止。", "success", 3000);
        break;

      case "waypoints_completed":
        applyStatus(data);
        addEventLog("多點路徑已全數走完並於終點平滑煞停。", "success");
        showToast("多點路徑已完成並平滑停止。", "success", 3800);
        break;

      case "waypoints_confirm_required":
        openWaypointConfirmModal(data);
        break;

      case "device_connected":
        setBanner(dom.disconnectBanner, "", "");
        addEventLog(`USB 裝置已連線：${data.name || data.udid}`, "success");
        showToast(`USB 裝置已連線：${data.name || shortenUdid(data.udid)}`, "success");
        refreshDeviceList();
        break;

      case "device_disconnected": {
        const wasLocked = Boolean(sessionStatus.locked);
        const prevDistM = Number(sessionStatus.distance_from_start_m || 0);

        // Immediately clear local keyboard & map target state; NEVER auto-reconnect!
        pressedDirs.clear();
        lastSentKeyboardBearing = null;
        updateKeycapHighlights(pressedDirs);
        pendingTargetUntil = 0;
        clearTargetVisuals();

        const msg = data.message || "USB 裝置連線已中斷，已立即停止步行並清除目標。";
        const isManual = data.reason === "user";
        if (!isManual) {
          setBanner(
            dom.disconnectBanner,
            "danger",
            `<strong>USB 連線已中斷（嚴禁自動重連）</strong><p>${escapeHtml(msg)} 建議重新接上 USB 並連線，回到真實定位附近後再點擊右上方「還原真實定位（Clear）」。</p>`
          );
          showToast(`${msg}（請重新連線並回到真實定位後還原）`, "danger", 6500);
          addEventLog(`斷線即停：${msg}`, "danger");
          openUnplugSafetyModal(msg, wasLocked, prevDistM);
        } else {
          setBanner(dom.disconnectBanner, "", "");
          showToast(msg, "info");
          addEventLog(msg, "info");
        }
        refreshDeviceList();
        break;
      }

      case "ddi_mounting":
        setBanner(dom.ddiBanner, "info", "<strong>DDI 掛載中</strong><p>正在檢查並掛載開發者映像檔（Developer Disk Image）…</p>");
        addEventLog("正在掛載 Developer Disk Image (DDI)…", "info");
        break;

      case "ddi_mounted":
        setBanner(dom.ddiBanner, "success", "<strong>DDI 已就緒</strong><p>Developer Disk Image 已成功掛載。</p>");
        addEventLog("Developer Disk Image (DDI) 掛載完成。", "success");
        break;

      case "ddi_not_mounted": {
        const hint = data.hint || "裝置未掛載 Developer Disk Image (DDI)，請先掛載 DDI 後再試。";
        setBanner(dom.ddiBanner, "warning", `<strong>未偵測到 DDI</strong><p>${escapeHtml(hint)}</p>`);
        addEventLog(`DDI 警告：${hint}`, "warning");
        showToast("裝置尚未掛載 DDI，請檢視連線面板提示。", "warning", 5500);
        break;
      }

      case "ddi_mount_failed": {
        const errMsg = data.error || "Developer Disk Image 掛載失敗。";
        setBanner(dom.ddiBanner, "danger", `<strong>DDI 掛載失敗</strong><p>${escapeHtml(errMsg)}</p>`);
        addEventLog(`DDI 掛載失敗：${errMsg}`, "danger");
        showToast(`DDI 掛載失敗：${errMsg}`, "danger", 5500);
        break;
      }

      case "guard_blocked": {
        const reason = data.error || data.message || "單步位移超過安全速限，已阻擋寫入並暫停。";
        addEventLog(`位移守衛攔截：${reason}`, "danger");
        showToast(`位移守衛已阻擋異常跳點：${reason}`, "danger", 6000);
        break;
      }

      case "error": {
        const reason = data.message || data.error || "後端回報未知錯誤。";
        addEventLog(`錯誤：${reason}`, "danger");
        showToast(reason, "danger", 5000);
        break;
      }

      case "pong":
        break;

      default:
        break;
    }
  }

  // ── Pure-USB Device Management ───────────────────────────

  async function refreshDeviceList() {
    dom.btnRefreshDevices.disabled = true;
    dom.btnRefreshDevices.textContent = "掃描中…";
    try {
      const devices = await apiRequest("/api/device/list");
      discoveredDevices = Array.isArray(devices) ? devices : [];
      renderDeviceList();
      updateLockButtonState();
    } catch (err) {
      addEventLog(`無法取得 USB 裝置清單：${err.message}`, "danger");
      showToast(`刷新裝置清單失敗：${err.message}`, "danger");
    } finally {
      dom.btnRefreshDevices.disabled = false;
      dom.btnRefreshDevices.textContent = "刷新清單";
    }
  }

  function renderDeviceList() {
    dom.deviceList.innerHTML = "";
    if (!discoveredDevices.length) {
      const empty = document.createElement("li");
      empty.className = "empty-state";
      empty.textContent = "未偵測到 USB 裝置。請確認傳輸線已連接、解鎖 iPhone 並點選「信任這部電腦」。";
      dom.deviceList.appendChild(empty);
      return;
    }

    const anotherConnected = hasConnectedDevice();
    const adminBlocked = isBlockedByAdminPrivilege();

    for (const dev of discoveredDevices) {
      const li = document.createElement("li");
      li.className = "device-item";

      const isThisConnected = dev.is_connected || (anotherConnected && sessionStatus.udid === dev.udid);

      const meta = document.createElement("div");
      meta.className = "device-meta";

      const nameRow = document.createElement("div");
      nameRow.className = "device-name-row";
      nameRow.innerHTML =
        `<span>${escapeHtml(dev.name || "iPhone")}</span>` +
        `<span class="tag">USB</span>` +
        `<span class="pill ${isThisConnected ? "pill-success" : "pill-neutral"}">` +
        `${isThisConnected ? "已連線" : `iOS ${escapeHtml(dev.ios_version || "?")}`}</span>`;

      const sub = document.createElement("div");
      sub.className = "device-sub mono";
      let subText = `iOS ${dev.ios_version || "?"} · ${shortenUdid(dev.udid)}`;
      if (dev.developer_mode_enabled === false) {
        subText += " · 尚未開啟開發者模式（請先執行 reveal-dev-mode.bat）";
      }
      sub.textContent = subText;

      meta.appendChild(nameRow);
      meta.appendChild(sub);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = isThisConnected
        ? "btn btn-danger-outline btn-compact"
        : "btn btn-primary btn-compact";
      btn.textContent = isThisConnected ? "中斷" : "連線";

      if (!isThisConnected && adminBlocked) {
        btn.disabled = true;
        btn.title = "需要系統管理員權限，請以管理員身分重新執行 start.bat";
      } else if (!isThisConnected && anotherConnected) {
        btn.disabled = true;
        btn.title = "單次僅支援連線一台 USB 裝置，請先中斷目前連線";
      }

      btn.addEventListener("click", () => {
        if (isThisConnected) {
          disconnectDevice(dev.udid);
        } else {
          connectUsbDevice(dev.udid, btn);
        }
      });

      li.appendChild(meta);
      li.appendChild(btn);
      dom.deviceList.appendChild(li);
    }
  }

  async function connectUsbDevice(udid, triggerBtn) {
    if (isBlockedByAdminPrivilege()) {
      showToast("需要系統管理員權限，請關閉並重新執行 start.bat（於 UAC 視窗點選「是」）。", "danger", 5500);
      return false;
    }
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "連線中…";
    }
    setBanner(dom.disconnectBanner, "", "");
    setBanner(dom.ddiBanner, "", "");
    try {
      const res = await apiRequest(`/api/device/${encodeURIComponent(udid)}/connect`, {
        method: "POST",
      });
      addEventLog(`USB 連線成功：${res.name || udid}（iOS ${res.ios_version || "?"}）`, "success");
      await fetchCurrentStatus();
      await refreshDeviceList();
      return true;
    } catch (err) {
      if (err.code === "admin_required") {
        systemInfo.is_admin = false;
        updateAdminPrivilegeGate();
      }
      addEventLog(`USB 連線失敗：${err.message}`, "danger");
      showToast(`USB 連線失敗：${err.message}`, "danger", 5500);
      await refreshDeviceList();
      return false;
    }
  }

  async function disconnectDevice(udid, { bypassSafety = false } = {}) {
    if (!udid) return;
    if (!bypassSafety && sessionStatus.locked) {
      openDisconnectConfirmModal(udid);
      return;
    }
    try {
      await apiRequest(`/api/device/${encodeURIComponent(udid)}/connect`, {
        method: "DELETE",
      });
      setBanner(dom.ddiBanner, "", "");
      await fetchCurrentStatus();
      await refreshDeviceList();
    } catch (err) {
      addEventLog(`中斷連線失敗：${err.message}`, "danger");
      showToast(`中斷連線失敗：${err.message}`, "danger");
    }
  }

  // ── Origin Setup & 200m Geolocation Accuracy Guard ───────

  function readStartCoordinateInputs() {
    const lat = Number.parseFloat(dom.inputStartLat.value.trim());
    const lng = Number.parseFloat(dom.inputStartLng.value.trim());
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return null;
    if (lat < -90 || lat > 90 || lng < -180 || lng > 180) return null;
    return { lat, lng };
  }

  function handleCoordinatePairPaste(ev) {
    const text = (ev.clipboardData || window.clipboardData)?.getData("text") || "";
    const parts = text.trim().split(/[\s,，]+/).filter(Boolean);
    if (parts.length === 2) {
      const lat = Number.parseFloat(parts[0]);
      const lng = Number.parseFloat(parts[1]);
      if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
        ev.preventDefault();
        dom.inputStartLat.value = lat.toFixed(6);
        dom.inputStartLng.value = lng.toFixed(6);
        updatePreviewMarker(lat, lng, null, true);
      }
    }
  }

  function onManualCoordInput() {
    const rawLat = dom.inputStartLat.value.trim();
    if (rawLat.includes(",") || rawLat.includes("，")) {
      const parts = rawLat.split(/[\s,，]+/).filter(Boolean);
      if (parts.length === 2) {
        const lat = Number.parseFloat(parts[0]);
        const lng = Number.parseFloat(parts[1]);
        if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
          dom.inputStartLat.value = lat.toFixed(6);
          dom.inputStartLng.value = lng.toFixed(6);
        }
      }
    }
    const parsed = readStartCoordinateInputs();
    if (parsed) {
      updatePreviewMarker(parsed.lat, parsed.lng, null, false);
    }
  }

  function detectComputerLocation() {
    if (sessionStatus.locked) return;

    if (!("geolocation" in navigator)) {
      setBanner(
        dom.geoStatusBox,
        "danger",
        "<strong>瀏覽器不支援定位功能</strong>" +
          "<p>無法偵測電腦位置，請改用「帶入上次紀錄座標」或手動輸入一次經緯度。</p>"
      );
      addEventLog("瀏覽器不支援 Geolocation API，請改用上次紀錄或手動輸入。", "warning");
      return;
    }

    dom.btnDetectGeo.disabled = true;
    dom.btnDetectGeo.textContent = "定位中…";
    setBanner(dom.geoStatusBox, "info", "<p>正在向瀏覽器請求高精度定位（逾時 10 秒）…</p>");

    navigator.geolocation.getCurrentPosition(
      (position) => {
        dom.btnDetectGeo.disabled = sessionStatus.locked;
        dom.btnDetectGeo.textContent = "偵測電腦位置";
        if (sessionStatus.locked) return;

        const lat = position.coords.latitude;
        const lng = position.coords.longitude;
        const accuracy = position.coords.accuracy;
        const maxAccuracy = Number(systemInfo.geo_accuracy_max_m || 200.0);

        if (Number.isFinite(accuracy) && accuracy <= maxAccuracy) {
          dom.inputStartLat.value = lat.toFixed(6);
          dom.inputStartLng.value = lng.toFixed(6);
          updatePreviewMarker(lat, lng, accuracy, true);

          setBanner(
            dom.geoStatusBox,
            "success",
            `<strong>定位成功（誤差 ±${accuracy.toFixed(1)} 公尺 ≤ ${maxAccuracy} 公尺）</strong>` +
              `<p class="mono">偵測座標：${lat.toFixed(6)}, ${lng.toFixed(6)} — 已自動帶入起點欄位。</p>`
          );
          addEventLog(
            `瀏覽器定位通過門檻（±${accuracy.toFixed(1)}m），已帶入 ${lat.toFixed(6)}, ${lng.toFixed(6)}。`,
            "success"
          );
        } else {
          // STRICT GUARD: NEVER overwrite start coordinate inputs when accuracy > 200m!
          const accLabel = Number.isFinite(accuracy) ? `±${Math.round(accuracy)} 公尺` : "未知誤差";
          setBanner(
            dom.geoStatusBox,
            "danger",
            `<strong>誤差過大（${accLabel} ＞ ${maxAccuracy} 公尺），已強制拒絕自動帶入</strong>` +
              `<p class="mono">回報座標：${lat.toFixed(6)}, ${lng.toFixed(6)}（未覆寫輸入欄）</p>` +
              "<p>桌面網路／IP 定位誤差過大，請改按上方「帶入上次紀錄座標」，或直接在下方手動輸入一次經緯度。</p>"
          );
          addEventLog(
            `起點誤差防呆觸發：瀏覽器定位誤差 ${accLabel} 超過 ${maxAccuracy}m，已拒絕自動帶入。`,
            "warning"
          );
          showToast(`定位誤差 ${accLabel} 超過 ${maxAccuracy}m，已拒絕自動帶入。`, "warning", 5000);
        }
      },
      (error) => {
        dom.btnDetectGeo.disabled = sessionStatus.locked;
        dom.btnDetectGeo.textContent = "偵測電腦位置";
        if (sessionStatus.locked) return;

        const reasonMap = {
          1: "使用者拒絕授權瀏覽器存取位置資訊。",
          2: "作業系統目前無法取得有效的定位來源。",
          3: "定位請求逾時（超過 10 秒）。",
        };
        const reason = reasonMap[error.code] || error.message || "未知定位錯誤。";

        // STRICT GUARD: NEVER overwrite inputs on failure!
        setBanner(
          dom.geoStatusBox,
          "warning",
          `<strong>電腦定位失敗（未覆寫起點欄位）</strong>` +
            `<p>${escapeHtml(reason)}請改按「帶入上次紀錄座標」，或手動輸入一次經緯度。</p>`
        );
        addEventLog(`電腦定位失敗：${reason}`, "warning");
      },
      {
        enableHighAccuracy: true,
        timeout: 10000,
        maximumAge: 0,
      }
    );
  }

  async function loadSavedStateCoordinates() {
    if (sessionStatus.locked) return;
    dom.btnLoadSaved.disabled = true;
    try {
      const res = await apiRequest("/api/system/saved-state");
      if (!res || !res.exists || !res.state) {
        setBanner(
          dom.geoStatusBox,
          "warning",
          "<strong>尚無上次紀錄座標</strong><p>尚未建立 <code>state.json</code> 紀錄，請手動輸入一次經緯度。</p>"
        );
        dom.inputStartLat.focus();
        addEventLog("尚無上次紀錄座標（state.json 不存在）。", "info");
        return;
      }

      const lat = Number(res.state.lat);
      const lng = Number(res.state.lng);
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
        throw new Error("state.json 內的座標資料無效");
      }

      dom.inputStartLat.value = lat.toFixed(6);
      dom.inputStartLng.value = lng.toFixed(6);
      updatePreviewMarker(lat, lng, null, true);

      const ts = res.state.updated_at ? new Date(res.state.updated_at) : null;
      const tsLabel = ts && !Number.isNaN(ts.getTime())
        ? ts.toLocaleString("zh-TW", { hour12: false })
        : (res.state.updated_at || "未知時間");

      setBanner(
        dom.geoStatusBox,
        "info",
        `<strong>已帶入上次紀錄座標</strong>` +
          `<p class="mono">${lat.toFixed(6)}, ${lng.toFixed(6)}（紀錄時間：${escapeHtml(tsLabel)}）</p>`
      );
      addEventLog(`已從 state.json 帶入上次座標：${lat.toFixed(6)}, ${lng.toFixed(6)}`, "info");
    } catch (err) {
      addEventLog(`讀取上次紀錄座標失敗：${err.message}`, "danger");
      showToast(`讀取上次紀錄失敗：${err.message}`, "danger");
    } finally {
      dom.btnLoadSaved.disabled = sessionStatus.locked;
    }
  }

  async function lockStartAndBegin() {
    if (sessionStatus.locked || isLockingInFlight) return;

    if (isBlockedByAdminPrivilege()) {
      showToast("需要系統管理員權限，請重新以管理員身分執行 start.bat。", "danger", 5500);
      return;
    }

    const coords = readStartCoordinateInputs();
    if (!coords) {
      showToast("請輸入有效的起點緯度（-90～90）與經度（-180～180）。", "warning");
      dom.inputStartLat.focus();
      return;
    }

    isLockingInFlight = true;
    dom.btnLockStart.disabled = true;

    try {
      // UX alignment: when exactly 1 USB device is detected and not yet connected,
      // automatically execute Step 1 (USB connect) before Step 2 (lock start).
      if (!hasConnectedDevice()) {
        if (discoveredDevices.length === 1) {
          const targetDev = discoveredDevices[0];
          dom.btnLockStart.textContent = "步驟 1/2：建立 USB 連線中…";
          const connectedOk = await connectUsbDevice(targetDev.udid, null);
          if (!connectedOk || !hasConnectedDevice()) {
            return;
          }
        } else {
          showToast("請先於「步驟 1」連接 USB 裝置後再鎖定起點。", "warning");
          return;
        }
      }

      const speedKmh = Number.parseFloat(dom.sliderSpeed.value);
      const body = {
        lat: coords.lat,
        lng: coords.lng,
        speed_kmh: Number.isFinite(speedKmh) ? speedKmh : systemInfo.default_speed_kmh,
      };
      if (sessionStatus.udid) {
        body.udid = sessionStatus.udid;
      }

      dom.btnLockStart.textContent = "步驟 2/2：鎖定並寫入起點中…";
      const res = await apiRequest("/api/location/lock", {
        method: "POST",
        body,
      });
      if (res && res.session) {
        applyStatus(res.session);
      } else {
        await fetchCurrentStatus();
      }
      setBanner(dom.geoStatusBox, "", "");
    } catch (err) {
      addEventLog(`鎖定起點失敗：${err.message}`, "danger");
      showToast(`鎖定起點失敗：${err.message}`, "danger", 5500);
    } finally {
      isLockingInFlight = false;
      updateLockButtonState();
    }
  }

  // ── Multi-Point Waypoint Route Planner & localStorage ────

  function setMapInteractionMode(mode) {
    mapInteractionMode = mode === "waypoints" ? "waypoints" : "single";
    const isWp = mapInteractionMode === "waypoints";

    dom.btnModeSingle.classList.toggle("active", !isWp);
    dom.btnModeSingle.setAttribute("aria-checked", String(!isWp));
    dom.btnModeWaypoints.classList.toggle("active", isWp);
    dom.btnModeWaypoints.setAttribute("aria-checked", String(isWp));
    dom.waypointToolbarControls.classList.toggle("hidden", !isWp);

    dom.mapEl.classList.toggle("locked-clickable", Boolean(sessionStatus.locked) || isWp);
    updateMapModeHint();
    updateWaypointToolbarState();
    renderWaypointVisuals();
  }

  function computePathDistanceMeters(points, roundTrip = false) {
    if (!Array.isArray(points) || points.length === 0) return 0;
    let legSum = 0;
    for (let i = 0; i < points.length - 1; i += 1) {
      legSum += haversineMeters(
        points[i].lat,
        points[i].lng,
        points[i + 1].lat,
        points[i + 1].lng
      );
    }
    if (roundTrip && points.length >= 2) {
      return legSum * 2;
    }
    return legSum;
  }

  function computePlannedMetrics() {
    const count = plannedWaypoints.length;
    const roundTrip = Boolean(dom.chkWpRoundTrip.checked);
    let routeDist = computePathDistanceMeters(plannedWaypoints, roundTrip);

    let approachDist = 0;
    if (sessionStatus.locked && sessionStatus.current_position && count > 0) {
      approachDist = haversineMeters(
        sessionStatus.current_position.lat,
        sessionStatus.current_position.lng,
        plannedWaypoints[0].lat,
        plannedWaypoints[0].lng
      );
      if (roundTrip && count === 1) {
        routeDist = approachDist;
      }
    }

    const totalWalkDist = approachDist + routeDist;
    const sliderVal = Number.parseFloat(dom.sliderSpeed.value);
    const speedKmh = Number.isFinite(sliderVal) && sliderVal > 0
      ? Math.min(sliderVal, systemInfo.max_speed_kmh)
      : systemInfo.default_speed_kmh;
    const etaSec = totalWalkDist > 0 ? totalWalkDist / (speedKmh / 3.6) : 0;

    return {
      count,
      routeDist,
      approachDist,
      totalWalkDist,
      etaSec,
      roundTrip,
    };
  }

  function updateWaypointToolbarState() {
    const isExecuting = sessionStatus.state === "walking_waypoints";
    const metrics = computePlannedMetrics();

    if (isExecuting && sessionStatus.waypoint_total > 0) {
      const rem = Number(sessionStatus.waypoint_remaining_m || 0);
      const speedKmh = Math.max(Number(sessionStatus.target_speed_kmh || systemInfo.default_speed_kmh), 0.5);
      const remEta = rem > 0 ? rem / (speedKmh / 3.6) : 0;
      dom.wpStatCount.textContent = `執行中 ${Math.min((sessionStatus.waypoint_index || 0) + 1, sessionStatus.waypoint_total)}/${sessionStatus.waypoint_total} 點`;
      dom.wpStatDistance.textContent = `剩餘 ${formatDistance(rem)}`;
      dom.wpStatEta.textContent = formatDuration(remEta);
    } else {
      dom.wpStatCount.textContent = `${metrics.count} 點`;
      const distText = metrics.approachDist > 10
        ? `路徑 ${formatDistance(metrics.routeDist)}（含銜接 ${formatDistance(metrics.totalWalkDist)}）`
        : `${formatDistance(metrics.routeDist)}${metrics.roundTrip && metrics.count >= 2 ? "（往返）" : ""}`;
      dom.wpStatDistance.textContent = distText;
      dom.wpStatEta.textContent = `預估 ${formatDuration(metrics.etaSec)}`;
    }

    dom.btnWpUndo.disabled = isExecuting || plannedWaypoints.length === 0;
    dom.btnWpClear.disabled = isExecuting || plannedWaypoints.length === 0;
    dom.chkWpRoundTrip.disabled = isExecuting;
    dom.btnSaveRoute.disabled = plannedWaypoints.length === 0;

    if (isExecuting) {
      dom.btnWpStart.disabled = false;
      dom.btnWpStart.className = "btn btn-danger-outline btn-compact";
      dom.btnWpStart.textContent = "停止路徑";
    } else {
      dom.btnWpStart.className = "btn btn-primary btn-compact";
      dom.btnWpStart.textContent = "開始執行路徑";
      dom.btnWpStart.disabled = !(sessionStatus.locked && plannedWaypoints.length > 0);
    }
  }

  function appendPlannedWaypoint(lat, lng) {
    if (plannedWaypoints.length >= 500) {
      showToast("單一路徑最多支援 500 個節點。", "warning");
      return;
    }
    plannedWaypoints.push({
      lat: Number(lat.toFixed(7)),
      lng: Number(lng.toFixed(7)),
    });
    updateWaypointToolbarState();
    renderWaypointVisuals();
  }

  function undoPlannedWaypoint() {
    if (sessionStatus.state === "walking_waypoints" || !plannedWaypoints.length) return;
    plannedWaypoints.pop();
    updateWaypointToolbarState();
    renderWaypointVisuals();
  }

  function clearPlannedWaypoints() {
    if (sessionStatus.state === "walking_waypoints" || !plannedWaypoints.length) return;
    plannedWaypoints = [];
    updateWaypointToolbarState();
    renderWaypointVisuals();
    addEventLog("已清除目前規劃的多點路徑。", "info");
  }

  async function startWaypointRoute(confirmFarStart = false) {
    if (sessionStatus.state === "walking_waypoints") {
      pauseWalking("使用者點擊停止多點路徑");
      return;
    }
    if (!sessionStatus.locked || !sessionStatus.current_position) {
      showToast("請先鎖定起點後再執行多點路徑。", "warning");
      return;
    }
    if (!plannedWaypoints.length) {
      showToast("請先於地圖上點擊至少 1 個路徑節點。", "warning");
      return;
    }

    // Clear any held keyboard state
    pressedDirs.clear();
    lastSentKeyboardBearing = null;
    updateKeycapHighlights(pressedDirs);

    const firstWp = plannedWaypoints[0];
    const distToFirst = haversineMeters(
      sessionStatus.current_position.lat,
      sessionStatus.current_position.lng,
      firstWp.lat,
      firstWp.lng
    );
    const farThreshold = Number(systemInfo.waypoint_far_start_confirm_m || 500.0);

    if (!confirmFarStart && distToFirst > farThreshold) {
      openWaypointConfirmModal({
        distance_to_first_m: distToFirst,
        distance_to_first_km: distToFirst / 1000,
        threshold_m: farThreshold,
        message:
          `目前鎖定位置距離此路徑第 1 點約 ${(distToFirst / 1000).toFixed(2)} 公里（超過 ${Math.round(farThreshold)} 公尺）。` +
          "系統嚴禁瞬移，將會依目前速限從目前位置直線平滑步行銜接至路徑第 1 點後再沿路徑前進。確定要開始執行嗎？",
      });
      return;
    }

    dom.btnWpStart.disabled = true;
    try {
      const roundTrip = Boolean(dom.chkWpRoundTrip.checked);
      const res = await apiRequest("/api/location/waypoints", {
        method: "POST",
        body: {
          waypoints: plannedWaypoints,
          round_trip: roundTrip,
          confirm_far_start: Boolean(confirmFarStart),
        },
      });

      if (res && res.status === "confirm_required") {
        openWaypointConfirmModal(res);
        return;
      }

      closeWaypointConfirmModal();
      if (res && res.session) {
        applyStatus(res.session);
      } else {
        await fetchCurrentStatus();
      }
      const modeDesc = roundTrip ? "原路折返（返抵第 1 點即停）" : "單次走完即停";
      addEventLog(
        `開始執行多點路徑（共 ${plannedWaypoints.length} 節點，${modeDesc}，由目前位置平滑步行銜接）。`,
        "success"
      );
      showToast(`已開始執行多點路徑（${modeDesc}）。`, "success", 3200);
    } catch (err) {
      addEventLog(`啟動多點路徑失敗：${err.message}`, "danger");
      showToast(`啟動路徑失敗：${err.message}`, "danger", 5000);
    } finally {
      updateWaypointToolbarState();
    }
  }

  function openWaypointConfirmModal(payload) {
    lastFocusedBeforeModal = document.activeElement;
    isWaypointModalOpen = true;

    const distM = Number(payload.distance_to_first_m || 0);
    const distKm = Number(payload.distance_to_first_km || distM / 1000);
    dom.waypointModalDistance.textContent =
      `距離路徑第 1 點：約 ${distKm.toFixed(2)} 公里（${Math.round(distM)} 公尺）`;
    dom.waypointModalMessage.textContent =
      payload.message ||
      `目前鎖定位置距離此路徑第 1 點約 ${distKm.toFixed(2)} 公里（超過 500 公尺）。系統嚴禁瞬移，將會從目前位置直線平滑步行銜接至第 1 點。確定要執行嗎？`;

    dom.waypointModalBackdrop.classList.remove("hidden");
    dom.btnWaypointCancel.focus();
  }

  function closeWaypointConfirmModal() {
    if (!isWaypointModalOpen) return;
    isWaypointModalOpen = false;
    dom.waypointModalBackdrop.classList.add("hidden");
    if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === "function") {
      lastFocusedBeforeModal.focus();
    }
    lastFocusedBeforeModal = null;
  }

  // ── localStorage Route Persistence + JSON Export/Import ──

  function sanitizeRouteObject(raw) {
    if (!raw || typeof raw !== "object") return null;
    const name = typeof raw.name === "string" ? raw.name.trim() : "";
    if (!name || !Array.isArray(raw.waypoints) || raw.waypoints.length === 0) {
      return null;
    }
    const cleanPoints = [];
    for (const pt of raw.waypoints.slice(0, 500)) {
      if (!pt || typeof pt !== "object") continue;
      const lat = Number(pt.lat);
      const lng = Number(pt.lng);
      if (
        Number.isFinite(lat) &&
        Number.isFinite(lng) &&
        lat >= -90 &&
        lat <= 90 &&
        lng >= -180 &&
        lng <= 180
      ) {
        cleanPoints.push({ lat: Number(lat.toFixed(7)), lng: Number(lng.toFixed(7)) });
      }
    }
    if (!cleanPoints.length) return null;
    return {
      id: typeof raw.id === "string" && raw.id.trim()
        ? raw.id.trim()
        : `route_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      name: name.slice(0, 60),
      waypoints: cleanPoints,
      round_trip: Boolean(raw.round_trip),
      created_at: typeof raw.created_at === "string" ? raw.created_at : new Date().toISOString(),
    };
  }

  function loadSavedRoutesFromStorage() {
    try {
      const rawText = window.localStorage.getItem(ROUTES_STORAGE_KEY);
      if (!rawText) {
        savedRoutes = [];
      } else {
        const parsed = JSON.parse(rawText);
        if (Array.isArray(parsed)) {
          savedRoutes = parsed.map(sanitizeRouteObject).filter(Boolean);
        } else {
          savedRoutes = [];
        }
      }
    } catch (_) {
      savedRoutes = [];
    }
    renderSavedRoutesList();
  }

  function persistSavedRoutesToStorage() {
    try {
      window.localStorage.setItem(ROUTES_STORAGE_KEY, JSON.stringify(savedRoutes));
    } catch (err) {
      showToast(`無法寫入瀏覽器儲存空間：${err.message}`, "danger");
    }
  }

  function renderSavedRoutesList() {
    dom.badgeSavedCount.textContent = `${savedRoutes.length} 條`;
    dom.savedRouteList.innerHTML = "";

    if (!savedRoutes.length) {
      const empty = document.createElement("li");
      empty.className = "empty-state";
      empty.textContent = "尚未儲存任何常用測試路線。切換至右側「多點路徑」並點擊地圖即可規劃。";
      dom.savedRouteList.appendChild(empty);
      return;
    }

    for (const route of savedRoutes) {
      const li = document.createElement("li");
      li.className = "saved-route-item";

      const dist = computePathDistanceMeters(route.waypoints, route.round_trip);
      const modeLabel = route.round_trip ? "原路折返" : "單次";

      const meta = document.createElement("div");
      meta.className = "saved-route-meta";
      meta.innerHTML =
        `<span class="saved-route-name" title="${escapeHtml(route.name)}">${escapeHtml(route.name)}</span>` +
        `<span class="saved-route-sub mono">${route.waypoints.length} 點 · ${formatDistance(dist)} · ${modeLabel}</span>`;

      const actions = document.createElement("div");
      actions.className = "saved-route-actions";

      const loadBtn = document.createElement("button");
      loadBtn.type = "button";
      loadBtn.className = "btn btn-secondary btn-compact";
      loadBtn.textContent = "載入";
      loadBtn.addEventListener("click", () => loadSavedRouteOntoMap(route));

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger-outline btn-compact";
      delBtn.textContent = "刪除";
      delBtn.addEventListener("click", () => deleteSavedRoute(route.id, route.name));

      actions.appendChild(loadBtn);
      actions.appendChild(delBtn);

      li.appendChild(meta);
      li.appendChild(actions);
      dom.savedRouteList.appendChild(li);
    }
  }

  function saveCurrentPlannedRoute() {
    if (!plannedWaypoints.length) {
      showToast("請先在「多點路徑」模式下點擊地圖規劃至少 1 個節點。", "warning");
      return;
    }
    const rawName = dom.inputRouteName.value.trim();
    if (!rawName) {
      showToast("請先輸入常用測試路線名稱。", "warning");
      dom.inputRouteName.focus();
      return;
    }

    const newRoute = sanitizeRouteObject({
      id: `route_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      name: rawName,
      waypoints: plannedWaypoints,
      round_trip: Boolean(dom.chkWpRoundTrip.checked),
      created_at: new Date().toISOString(),
    });
    if (!newRoute) return;

    savedRoutes.unshift(newRoute);
    persistSavedRoutesToStorage();
    renderSavedRoutesList();
    dom.inputRouteName.value = "";
    addEventLog(`已將「${newRoute.name}」（${newRoute.waypoints.length} 點）儲存至瀏覽器 localStorage。`, "success");
    showToast(`已儲存常用測試路線「${newRoute.name}」。`, "success", 3000);
  }

  function loadSavedRouteOntoMap(route) {
    if (sessionStatus.state === "walking_waypoints") {
      showToast("目前正在執行路徑中，請先按下「停止路徑」或「暫停」後再載入新路線。", "warning", 4500);
      return;
    }
    plannedWaypoints = route.waypoints.map((pt) => ({ lat: pt.lat, lng: pt.lng }));
    dom.chkWpRoundTrip.checked = Boolean(route.round_trip);
    setMapInteractionMode("waypoints");

    if (map && plannedWaypoints.length > 0) {
      setFollowPosition(false);
      if (plannedWaypoints.length === 1) {
        map.setView([plannedWaypoints[0].lat, plannedWaypoints[0].lng], Math.max(map.getZoom(), 16));
      } else {
        const bounds = window.L.latLngBounds(plannedWaypoints.map((p) => [p.lat, p.lng]));
        map.fitBounds(bounds, { padding: [48, 48], maxZoom: 17 });
      }
    }

    addEventLog(
      `已載入常用測試路線「${route.name}」（${route.waypoints.length} 點；不瞬移，點擊「開始執行路徑」後將從目前位置平滑步行銜接第 1 點）。`,
      "info"
    );
    showToast(`已載入路線「${route.name}」，確認後點擊「開始執行路徑」。`, "info", 3800);
  }

  function deleteSavedRoute(routeId, routeName) {
    savedRoutes = savedRoutes.filter((r) => r.id !== routeId);
    persistSavedRoutesToStorage();
    renderSavedRoutesList();
    addEventLog(`已刪除常用測試路線「${routeName}」。`, "info");
    showToast(`已刪除路線「${routeName}」。`, "info", 2600);
  }

  function exportSavedRoutesJson() {
    if (!savedRoutes.length) {
      showToast("目前沒有已儲存的常用測試路線可供匯出。", "warning");
      return;
    }
    const payload = {
      app: "WalkSim-iOS",
      version: 1,
      exported_at: new Date().toISOString(),
      routes: savedRoutes,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const stamp = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    const a = document.createElement("a");
    a.href = url;
    a.download = `walksim-routes-${stamp}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    addEventLog(`已匯出 ${savedRoutes.length} 條常用測試路線 JSON 備份。`, "success");
    showToast(`已匯出 ${savedRoutes.length} 條路線 JSON 備份。`, "success", 3000);
  }

  async function importSavedRoutesJson(file) {
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text);
      const rawList = Array.isArray(parsed)
        ? parsed
        : (parsed && Array.isArray(parsed.routes) ? parsed.routes : null);
      if (!rawList) {
        throw new Error("JSON 格式不符（需為路線陣列或包含 routes 欄位）。");
      }

      const existingIds = new Set(savedRoutes.map((r) => r.id));
      let importedCount = 0;
      for (const item of rawList) {
        const clean = sanitizeRouteObject(item);
        if (!clean) continue;
        while (existingIds.has(clean.id)) {
          clean.id = `route_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
        }
        existingIds.add(clean.id);
        savedRoutes.unshift(clean);
        importedCount += 1;
      }

      if (importedCount === 0) {
        throw new Error("檔案內未找到任何有效的路線與經緯度節點。");
      }

      persistSavedRoutesToStorage();
      renderSavedRoutesList();
      addEventLog(`已從 JSON 備份匯入 ${importedCount} 條常用測試路線。`, "success");
      showToast(`成功匯入 ${importedCount} 條常用測試路線。`, "success", 3500);
    } catch (err) {
      addEventLog(`匯入路線 JSON 失敗：${err.message}`, "danger");
      showToast(`匯入失敗：${err.message}`, "danger", 5000);
    } finally {
      dom.fileImportRoutes.value = "";
    }
  }

  // ── Walking Controls (Keyboard + Map Click) ──────────────

  const KEY_CODE_TO_DIR = {
    KeyW: "N",
    ArrowUp: "N",
    KeyS: "S",
    ArrowDown: "S",
    KeyA: "W",
    ArrowLeft: "W",
    KeyD: "E",
    ArrowRight: "E",
  };

  const TEXT_INPUT_TYPES = new Set([
    "text",
    "search",
    "url",
    "tel",
    "email",
    "password",
    "number",
    "date",
    "datetime-local",
    "month",
    "time",
    "week",
  ]);

  function isEditableElement(el) {
    if (!el) return false;
    if (el.isContentEditable) return true;
    const tag = (el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA" || tag === "SELECT") return true;
    if (tag === "INPUT") {
      const type = (el.type || "text").toLowerCase();
      return TEXT_INPUT_TYPES.has(type);
    }
    return false;
  }

  function isRangeSliderFocused() {
    const el = document.activeElement;
    return (
      Boolean(el) &&
      (el.tagName || "").toUpperCase() === "INPUT" &&
      (el.type || "").toLowerCase() === "range"
    );
  }

  function computeBearingFromDirs(dirs) {
    const dy = (dirs.has("N") ? 1 : 0) - (dirs.has("S") ? 1 : 0);
    const dx = (dirs.has("E") ? 1 : 0) - (dirs.has("W") ? 1 : 0);
    if (dx === 0 && dy === 0) return null;

    if (dx === 0 && dy === 1) return 0;
    if (dx === 1 && dy === 1) return 45;
    if (dx === 1 && dy === 0) return 90;
    if (dx === 1 && dy === -1) return 135;
    if (dx === 0 && dy === -1) return 180;
    if (dx === -1 && dy === -1) return 225;
    if (dx === -1 && dy === 0) return 270;
    if (dx === -1 && dy === 1) return 315;
    return null;
  }

  function updateKeycapHighlights(dirs) {
    dom.keyN.classList.toggle("active", dirs.has("N"));
    dom.keyS.classList.toggle("active", dirs.has("S"));
    dom.keyW.classList.toggle("active", dirs.has("W"));
    dom.keyE.classList.toggle("active", dirs.has("E"));
  }

  function sendKeyboardInput(bearing, active) {
    const sent = sendWsMessage("keyboard_input", { bearing, active });
    if (!sent) {
      apiRequest("/api/location/keyboard", {
        method: "POST",
        body: { bearing, active },
      }).catch((err) => {
        addEventLog(`鍵盤控制請求失敗：${err.message}`, "danger");
      });
    }
  }

  function sendKeyboardStop() {
    const sent = sendWsMessage("keyboard_stop");
    if (!sent && sessionStatus.locked) {
      apiRequest("/api/location/keyboard", {
        method: "POST",
        body: { active: false },
      }).catch(() => {});
    }
  }

  function handleKeyDown(ev) {
    if (isRestoreModalOpen) {
      if (ev.code === "Escape") closeRestoreModal();
      return;
    }
    if (isWaypointModalOpen) {
      if (ev.code === "Escape") closeWaypointConfirmModal();
      return;
    }
    if (isDisconnectSafetyModalOpen) {
      if (ev.code === "Escape") closeDisconnectSafetyModal();
      return;
    }
    if (!sessionStatus.locked) return;
    if (ev.ctrlKey || ev.altKey || ev.metaKey) return;
    if (isEditableElement(document.activeElement)) return;

    if (ev.code === "Space") {
      ev.preventDefault();
      const note = sessionStatus.state === "walking_waypoints"
        ? "按下空白鍵，已中止多點路徑並暫停"
        : "按下空白鍵暫停";
      pauseWalking(note);
      return;
    }

    const dir = KEY_CODE_TO_DIR[ev.code];
    if (!dir) return;
    if (ev.code.startsWith("Arrow") && isRangeSliderFocused()) return;

    ev.preventDefault();
    if (ev.repeat && pressedDirs.has(dir)) {
      return;
    }

    if (sessionStatus.state === "walking_waypoints") {
      addEventLog("按下鍵盤方向鍵，已立即中止多點路徑並交還手動控制。", "info");
    }

    pressedDirs.add(dir);
    updateKeycapHighlights(pressedDirs);

    // Pressing any movement key immediately cancels single target or active waypoint route
    pendingTargetUntil = 0;
    clearTargetVisuals();

    const bearing = computeBearingFromDirs(pressedDirs);
    if (bearing !== null) {
      if (bearing !== lastSentKeyboardBearing) {
        lastSentKeyboardBearing = bearing;
        sendKeyboardInput(bearing, true);
      }
    } else if (lastSentKeyboardBearing !== null) {
      lastSentKeyboardBearing = null;
      sendKeyboardStop();
    }
  }

  function handleKeyUp(ev) {
    const dir = KEY_CODE_TO_DIR[ev.code];
    if (!dir || !pressedDirs.has(dir)) return;

    pressedDirs.delete(dir);
    updateKeycapHighlights(pressedDirs);

    if (!sessionStatus.locked) {
      lastSentKeyboardBearing = null;
      return;
    }

    const bearing = computeBearingFromDirs(pressedDirs);
    if (bearing === null) {
      if (lastSentKeyboardBearing !== null) {
        lastSentKeyboardBearing = null;
        sendKeyboardStop();
      }
    } else if (bearing !== lastSentKeyboardBearing) {
      lastSentKeyboardBearing = bearing;
      sendKeyboardInput(bearing, true);
    }
  }

  function releaseAllKeysSafely(reason) {
    const hadInput = pressedDirs.size > 0 || lastSentKeyboardBearing !== null;
    pressedDirs.clear();
    lastSentKeyboardBearing = null;
    updateKeycapHighlights(pressedDirs);

    if (sessionStatus.locked && (hadInput || sessionStatus.state === "walking_keyboard")) {
      sendKeyboardStop();
      addEventLog(`${reason}，已自動停止鍵盤移動以防卡鍵。`, "info");
    }
  }

  function handleMapClick(lat, lng) {
    // Waypoint planning mode: append node on map click (allowed even before lock, except while actively executing)
    if (mapInteractionMode === "waypoints") {
      if (sessionStatus.state === "walking_waypoints") {
        showToast("多點路徑執行中，請先按下「停止路徑」或空白鍵後再編輯節點。", "warning", 3200);
        return;
      }
      appendPlannedWaypoint(lat, lng);
      return;
    }

    // Single-point mode: strictly only allowed in locked state
    if (!sessionStatus.locked) {
      return;
    }

    // Clear held keyboard state if any
    pressedDirs.clear();
    lastSentKeyboardBearing = null;
    updateKeycapHighlights(pressedDirs);

    const target = {
      lat: Number(lat.toFixed(7)),
      lng: Number(lng.toFixed(7)),
    };

    pendingTargetUntil = Date.now() + 700;
    renderTargetVisuals(sessionStatus.current_position, target);

    const sent = sendWsMessage("set_target", target);
    if (!sent) {
      apiRequest("/api/location/target", {
        method: "POST",
        body: target,
      })
        .then((res) => {
          if (res && res.session) applyStatus(res.session);
        })
        .catch((err) => {
          pendingTargetUntil = 0;
          clearTargetVisuals();
          addEventLog(`設定地圖目標失敗：${err.message}`, "danger");
          showToast(`設定目標失敗：${err.message}`, "danger");
        });
    }
  }

  // ── Speed Control, Pause & Restore (150m Modal) ──────────

  function pushSpeedUpdate(speedKmh) {
    const sent = sendWsMessage("set_speed", { speed_kmh: speedKmh });
    if (!sent) {
      apiRequest("/api/location/speed", {
        method: "POST",
        body: { speed_kmh: speedKmh },
      }).catch((err) => {
        addEventLog(`更新速度失敗：${err.message}`, "danger");
      });
    }
  }

  function handleSpeedInput() {
    isAdjustingSpeed = true;
    const speedKmh = Number.parseFloat(dom.sliderSpeed.value);
    updateSpeedDisplay(speedKmh);

    if (speedThrottleTimer) {
      window.clearTimeout(speedThrottleTimer);
    }
    speedThrottleTimer = window.setTimeout(() => {
      speedThrottleTimer = null;
      pushSpeedUpdate(speedKmh);
    }, 80);
  }

  function handleSpeedChange() {
    isAdjustingSpeed = false;
    if (speedThrottleTimer) {
      window.clearTimeout(speedThrottleTimer);
      speedThrottleTimer = null;
    }
    const speedKmh = Number.parseFloat(dom.sliderSpeed.value);
    updateSpeedDisplay(speedKmh);
    pushSpeedUpdate(speedKmh);
  }

  function pauseWalking(note = "") {
    if (!sessionStatus.locked) return;
    pressedDirs.clear();
    lastSentKeyboardBearing = null;
    updateKeycapHighlights(pressedDirs);
    pendingTargetUntil = 0;
    clearTargetVisuals();

    const sent = sendWsMessage("pause");
    if (!sent) {
      apiRequest("/api/location/pause", { method: "POST" })
        .then((res) => {
          if (res && res.session) applyStatus(res.session);
        })
        .catch((err) => {
          addEventLog(`暫停失敗：${err.message}`, "danger");
          showToast(`暫停失敗：${err.message}`, "danger");
        });
    }
    if (note) {
      addEventLog(note, "info");
    }
  }

  async function requestRestoreLocation(force = false) {
    dom.btnRestore.disabled = true;
    if (force) {
      dom.btnRestoreConfirm.disabled = true;
      dom.btnRestoreConfirm.textContent = "還原中…";
    }

    try {
      const res = await apiRequest("/api/location/restore", {
        method: "POST",
        body: { force },
      });

      if (res && res.status === "confirm_required") {
        openRestoreModal(res);
        dom.btnRestore.disabled = false;
        return;
      }

      // Restored cleanly
      closeRestoreModal();
      pressedDirs.clear();
      lastSentKeyboardBearing = null;
      updateKeycapHighlights(pressedDirs);
      pendingTargetUntil = 0;
      clearSessionMapLayers();
      setBanner(dom.ddiBanner, "", "");
      setBanner(dom.disconnectBanner, "", "");

      if (res && res.session) {
        applyStatus(res.session);
      } else {
        await fetchCurrentStatus();
      }
      await refreshDeviceList();

      showToast(res?.message || "已還原真實定位並中斷連線。", "success");
      addEventLog(res?.message || "已還原真實定位並中斷連線。", "success");
    } catch (err) {
      addEventLog(`還原真實定位失敗：${err.message}`, "danger");
      showToast(`還原失敗：${err.message}`, "danger", 5500);
      dom.btnRestore.disabled = false;
    } finally {
      dom.btnRestoreConfirm.disabled = false;
      dom.btnRestoreConfirm.textContent = "確定立即還原";
    }
  }

  function openRestoreModal(checkPayload) {
    lastFocusedBeforeModal = document.activeElement;
    isRestoreModalOpen = true;

    const distM = Number(checkPayload.distance_m || 0);
    const distKm = Number(checkPayload.distance_km || distM / 1000);
    dom.restoreModalDistance.textContent =
      `距離初始起點：約 ${distKm.toFixed(2)} 公里（${Math.round(distM)} 公尺）`;
    dom.restoreModalMessage.textContent =
      checkPayload.message ||
      `目前位置距離初始起點約 ${distKm.toFixed(2)} 公里，直接還原將使裝置定位瞬間跳回真實位置。確定要立即還原嗎？`;

    dom.restoreModalBackdrop.classList.remove("hidden");
    dom.btnRestoreCancel.focus();
  }

  function closeRestoreModal() {
    if (!isRestoreModalOpen) return;
    isRestoreModalOpen = false;
    dom.restoreModalBackdrop.classList.add("hidden");
    if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === "function") {
      lastFocusedBeforeModal.focus();
    }
    lastFocusedBeforeModal = null;
  }

  function openDisconnectConfirmModal(udid) {
    lastFocusedBeforeModal = document.activeElement;
    isDisconnectSafetyModalOpen = true;
    pendingDisconnectUdid = udid;

    const distM = Number(sessionStatus.distance_from_start_m || 0);
    dom.disconnectSafetyModalTitle.textContent = "中斷連線前安全提醒";
    if (distM > 0) {
      const distKm = distM / 1000;
      dom.disconnectSafetyModalDistance.textContent =
        `目前距初始起點：約 ${distKm.toFixed(2)} 公里（${Math.round(distM)} 公尺）`;
      dom.disconnectSafetyModalDistance.classList.remove("hidden");
    } else {
      dom.disconnectSafetyModalDistance.classList.add("hidden");
    }

    dom.disconnectSafetyModalMessage.textContent =
      "目前仍處於模擬定位鎖定狀態。建議先移動回真實定位附近，再點擊右上方「還原真實定位（Clear）」，避免直接中斷連線造成定位殘留或異常跳動。確定要直接中斷連線嗎？";
    dom.btnDisconnectSafetyCancel.textContent = "返回操作";
    dom.btnDisconnectSafetyConfirm.classList.remove("hidden");
    dom.disconnectSafetyModalBackdrop.classList.remove("hidden");
    dom.btnDisconnectSafetyCancel.focus();
  }

  function openUnplugSafetyModal(reasonMsg, wasLocked, prevDistM) {
    lastFocusedBeforeModal = document.activeElement;
    isDisconnectSafetyModalOpen = true;
    pendingDisconnectUdid = null;

    dom.disconnectSafetyModalTitle.textContent = "USB 連線已中斷 — 還原定位建議";
    if (wasLocked && prevDistM > 0) {
      const distKm = prevDistM / 1000;
      dom.disconnectSafetyModalDistance.textContent =
        `斷線前距初始起點：約 ${distKm.toFixed(2)} 公里（${Math.round(prevDistM)} 公尺）`;
      dom.disconnectSafetyModalDistance.classList.remove("hidden");
    } else {
      dom.disconnectSafetyModalDistance.classList.add("hidden");
    }

    dom.disconnectSafetyModalMessage.textContent =
      `${reasonMsg} 系統已立即停止步行且不會自動重連。若 iPhone 目前仍停留在模擬座標，建議重新插回 USB 線並連線，移動回真實定位附近後，再點擊右上方「還原真實定位（Clear）」。`;
    dom.btnDisconnectSafetyCancel.textContent = "我知道了";
    dom.btnDisconnectSafetyConfirm.classList.add("hidden");
    dom.disconnectSafetyModalBackdrop.classList.remove("hidden");
    dom.btnDisconnectSafetyCancel.focus();
  }

  function closeDisconnectSafetyModal() {
    if (!isDisconnectSafetyModalOpen) return;
    isDisconnectSafetyModalOpen = false;
    pendingDisconnectUdid = null;
    dom.disconnectSafetyModalBackdrop.classList.add("hidden");
    if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === "function") {
      lastFocusedBeforeModal.focus();
    }
    lastFocusedBeforeModal = null;
  }

  // ── Miscellaneous Actions ────────────────────────────────

  async function fetchCurrentStatus() {
    try {
      const status = await apiRequest("/api/location/status");
      applyStatus(status);
    } catch (err) {
      addEventLog(`讀取目前狀態失敗：${err.message}`, "danger");
    }
  }

  async function openBackendLog() {
    dom.btnOpenLog.disabled = true;
    try {
      const res = await apiRequest("/api/system/open-log", { method: "POST" });
      showToast(`已開啟日誌：${res.path || "backend.log"}`, "info", 3000);
    } catch (err) {
      showToast(`無法開啟日誌：${err.message}`, "warning");
      addEventLog(`開啟日誌失敗：${err.message}`, "warning");
    } finally {
      dom.btnOpenLog.disabled = false;
    }
  }

  function centerMapOnActivePosition() {
    if (!map) return;
    if (sessionStatus.current_position) {
      map.setView(
        [sessionStatus.current_position.lat, sessionStatus.current_position.lng],
        Math.max(map.getZoom(), 16)
      );
      setFollowPosition(true);
      return;
    }
    const preview = readStartCoordinateInputs();
    if (preview) {
      map.setView([preview.lat, preview.lng], Math.max(map.getZoom(), 16));
      return;
    }
    showToast("目前尚未設定起點或鎖定定位。", "info", 2500);
  }

  // ── Event Binding & Bootstrap ────────────────────────────

  function bindEvents() {
    dom.btnOpenLog.addEventListener("click", openBackendLog);

    dom.btnRefreshDevices.addEventListener("click", refreshDeviceList);
    dom.btnDisconnectActive.addEventListener("click", () => disconnectDevice(sessionStatus.udid));

    dom.btnDetectGeo.addEventListener("click", detectComputerLocation);
    dom.btnLoadSaved.addEventListener("click", loadSavedStateCoordinates);
    dom.inputStartLat.addEventListener("paste", handleCoordinatePairPaste);
    dom.inputStartLat.addEventListener("input", onManualCoordInput);
    dom.inputStartLng.addEventListener("input", onManualCoordInput);
    dom.btnLockStart.addEventListener("click", lockStartAndBegin);

    dom.sliderSpeed.addEventListener("input", handleSpeedInput);
    dom.sliderSpeed.addEventListener("change", handleSpeedChange);

    dom.btnPause.addEventListener("click", () => pauseWalking("點擊暫停按鈕"));
    dom.btnRestore.addEventListener("click", () => requestRestoreLocation(false));

    // Map interaction mode & waypoint controls
    dom.btnModeSingle.addEventListener("click", () => setMapInteractionMode("single"));
    dom.btnModeWaypoints.addEventListener("click", () => setMapInteractionMode("waypoints"));
    dom.chkWpRoundTrip.addEventListener("change", updateWaypointToolbarState);
    dom.btnWpUndo.addEventListener("click", undoPlannedWaypoint);
    dom.btnWpClear.addEventListener("click", clearPlannedWaypoints);
    dom.btnWpStart.addEventListener("click", () => startWaypointRoute(false));

    // Saved routes (localStorage + JSON export/import)
    dom.btnSaveRoute.addEventListener("click", saveCurrentPlannedRoute);
    dom.inputRouteName.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        saveCurrentPlannedRoute();
      }
    });
    dom.btnExportRoutes.addEventListener("click", exportSavedRoutesJson);
    dom.btnImportRoutes.addEventListener("click", () => dom.fileImportRoutes.click());
    dom.fileImportRoutes.addEventListener("change", () => {
      const file = dom.fileImportRoutes.files && dom.fileImportRoutes.files[0];
      if (file) importSavedRoutesJson(file);
    });

    // Modals
    dom.btnRestoreCancel.addEventListener("click", closeRestoreModal);
    dom.btnRestoreConfirm.addEventListener("click", () => requestRestoreLocation(true));
    dom.restoreModalBackdrop.addEventListener("click", (ev) => {
      if (ev.target === dom.restoreModalBackdrop) closeRestoreModal();
    });

    dom.btnWaypointCancel.addEventListener("click", closeWaypointConfirmModal);
    dom.btnWaypointConfirm.addEventListener("click", () => startWaypointRoute(true));
    dom.waypointModalBackdrop.addEventListener("click", (ev) => {
      if (ev.target === dom.waypointModalBackdrop) closeWaypointConfirmModal();
    });

    dom.btnDisconnectSafetyCancel.addEventListener("click", closeDisconnectSafetyModal);
    dom.btnDisconnectSafetyConfirm.addEventListener("click", () => {
      const targetUdid = pendingDisconnectUdid;
      closeDisconnectSafetyModal();
      if (targetUdid) {
        disconnectDevice(targetUdid, { bypassSafety: true });
      }
    });
    dom.disconnectSafetyModalBackdrop.addEventListener("click", (ev) => {
      if (ev.target === dom.disconnectSafetyModalBackdrop) closeDisconnectSafetyModal();
    });

    // Warn before closing browser window/tab while device is connected or simulation is active
    window.addEventListener("beforeunload", (ev) => {
      if (sessionStatus.locked || hasConnectedDevice()) {
        ev.preventDefault();
        ev.returnValue = "";
      }
    });

    dom.btnClearEvents.addEventListener("click", () => {
      dom.eventLogList.innerHTML = "";
      addEventLog("已清除畫面事件顯示。", "info");
    });

    dom.btnFollowPos.addEventListener("click", () => {
      setFollowPosition(!followPosition);
      if (followPosition && sessionStatus.current_position && map) {
        map.panTo([sessionStatus.current_position.lat, sessionStatus.current_position.lng]);
      }
    });
    dom.btnCenterPos.addEventListener("click", centerMapOnActivePosition);

    // Keyboard 8-way & anti-stuck key protection
    window.addEventListener("keydown", handleKeyDown);
    window.addEventListener("keyup", handleKeyUp);
    window.addEventListener("blur", () => releaseAllKeysSafely("視窗失去焦點"));
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        releaseAllKeysSafely("分頁切換至背景");
      }
    });
  }

  async function init() {
    initMap();
    loadSavedRoutesFromStorage();
    bindEvents();

    // Load system constants & privilege info, initial status snapshot, and read-only USB device list
    await loadSystemInfo();
    await fetchCurrentStatus();
    connectWebSocket();
    refreshDeviceList();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
