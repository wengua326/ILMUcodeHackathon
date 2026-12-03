/* ==========================================================================
   JomBas — Frontend Commute Controller & Interactive Leaflet Map
   ========================================================================== */

(() => {
  const state = {
    routeId: "T7890",
    stopId: "1008483",
    userLat: 3.1066,
    userLon: 101.6641,
    demoMode: false,
    replayTick: 0,
    replayPlaying: true,
    simulateRain: false,
    webWatchEnabled: false,
    lastNotifiedKey: null,
    routes: [],
    presets: [],
    stops: [],
    lastEtaResponse: null,
    autoPollTimer: null,
    replayTimer: null,
    hasAutoSwitchedEmptyOnce: false,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  // Leaflet map objects
  let map = null;
  let routePolylineLayer = null;
  let stopDotsLayer = null;
  let targetStopMarker = null;
  let userMarker = null;
  let walkLineLayer = null;
  let busMarkersLayer = null;
  let hasFitBoundsForRoute = null;

  // ------------------------------------------------------------------------
  // Initialization
  // ------------------------------------------------------------------------
  async function init() {
    initMap();
    bindEvents();
    await Promise.all([loadPresets(), loadRoutes(), loadStats()]);
    await selectRoute(state.routeId, state.stopId);
    startAutoRefresh();
  }

  function initMap() {
    map = L.map("map", {
      center: [state.userLat, state.userLon],
      zoom: 14,
      zoomControl: true,
    });

    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 19,
    }).addTo(map);

    routePolylineLayer = L.layerGroup().addTo(map);
    stopDotsLayer = L.layerGroup().addTo(map);
    walkLineLayer = L.layerGroup().addTo(map);
    busMarkersLayer = L.layerGroup().addTo(map);

    map.on("click", (e) => {
      setUserLocation(e.latlng.lat, e.latlng.lng, "Map pin");
    });
  }

  function bindEvents() {
    $("btn-mode-live").addEventListener("click", () => setMode(false));
    $("btn-mode-replay").addEventListener("click", () => setMode(true));

    $("btn-toggle-rain").addEventListener("click", () => {
      state.simulateRain = !state.simulateRain;
      $("btn-toggle-rain").classList.toggle("is-on", state.simulateRain);
      $("btn-toggle-rain").innerHTML = state.simulateRain
        ? '<span aria-hidden="true">☔</span><span>Rain Test ON</span>'
        : '<span aria-hidden="true">🌧</span><span>Test Rain</span>';
      refreshEta();
    });

    $("btn-refresh").addEventListener("click", () => refreshEta());

    $("btn-replay-play").addEventListener("click", () => {
      state.replayPlaying = !state.replayPlaying;
      $("btn-replay-play").textContent = state.replayPlaying ? "⏸ Pause" : "▶ Play";
    });

    $("replay-scrubber").addEventListener("input", (e) => {
      state.replayTick = Number(e.target.value);
      updateReplayTickLabel();
      refreshEta();
    });

    $("btn-watch-web").addEventListener("click", toggleWebWatch);
    $("btn-gps-locate").addEventListener("click", requestUserGPS);
    $("btn-recenter").addEventListener("click", recenterMap);
    $("btn-jump-live").addEventListener("click", jumpToActiveLiveRoute);

    $("route-search").addEventListener("input", renderRouteSelect);
    $("chk-live-only").addEventListener("change", renderRouteSelect);

    $("select-route").addEventListener("change", async (e) => {
      const rid = e.target.value;
      if (rid) {
        hasFitBoundsForRoute = null;
        await selectRoute(rid, null);
      }
    });

    $("select-stop").addEventListener("change", (e) => {
      const sid = e.target.value;
      if (sid) {
        state.stopId = sid;
        // Gently position user ~260m away if user hasn't explicitly placed near this route
        const stopObj = state.stops.find((s) => s.stop_id === sid);
        if (stopObj && distanceMeters(state.userLat, state.userLon, stopObj.lat, stopObj.lon) > 2500) {
          state.userLat = Number((stopObj.lat - 0.0018).toFixed(5));
          state.userLon = Number((stopObj.lon - 0.0014).toFixed(5));
        }
        highlightTargetStop();
        refreshEta();
      }
    });

    $("btn-checkin-caught").addEventListener("click", () => submitCheckin("caught"));
    $("btn-checkin-missed").addEventListener("click", () => submitCheckin("missed"));
  }

  // ------------------------------------------------------------------------
  // Data Loading
  // ------------------------------------------------------------------------
  async function loadPresets() {
    try {
      const res = await fetch("/api/presets");
      const data = await res.json();
      state.presets = data.presets || [];
      renderPresetChips();
    } catch (err) {
      console.error("Failed to load presets", err);
    }
  }

  async function loadRoutes() {
    try {
      const res = await fetch("/api/routes");
      const data = await res.json();
      state.routes = data.routes || [];
      const activeRoutes = state.routes.filter((r) => r.live_bus_count > 0);
      const totalBuses = activeRoutes.reduce((acc, r) => acc + r.live_bus_count, 0);
      $("live-fleet-summary").textContent =
        totalBuses > 0
          ? `${totalBuses} live buses on ${activeRoutes.length} routes`
          : "Off-hours (0 live buses)";
      renderRouteSelect();
    } catch (err) {
      console.error("Failed to load routes", err);
      $("live-fleet-summary").textContent = "Route list error";
    }
  }

  async function selectRoute(routeId, preferredStopId) {
    state.routeId = routeId;
    renderPresetChips();

    try {
      const [stopsRes, shapeRes] = await Promise.all([
        fetch(`/api/routes/${encodeURIComponent(routeId)}/stops`),
        fetch(`/api/routes/${encodeURIComponent(routeId)}/shape`),
      ]);
      const stopsData = await stopsRes.json();
      const shapeData = await shapeRes.json();

      state.stops = stopsData.stops || [];
      renderStopSelect(preferredStopId);
      drawRouteGeometry(shapeData.shapes || []);
      highlightTargetStop();
      await refreshEta();
    } catch (err) {
      console.error("Error selecting route", err);
      renderErrorState("Unable to load route geometry from Rapid KL GTFS.");
    }
  }

  async function refreshEta() {
    if (!state.routeId || !state.stopId) return;
    const params = new URLSearchParams({
      route_id: state.routeId,
      stop_id: state.stopId,
      user_lat: String(state.userLat),
      user_lon: String(state.userLon),
      demo_mode: String(state.demoMode),
      replay_tick: String(state.replayTick),
      simulate_rain: String(state.simulateRain),
    });

    try {
      const res = await fetch(`/api/eta?${params.toString()}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      state.lastEtaResponse = data;
      renderEtaResponse(data);
      updateBusMarkers(data);
      maybeFireWebNotification(data);
    } catch (err) {
      console.error("ETA fetch error", err);
      renderErrorState("Temporary timeout contacting ETA engine. Retrying shortly…");
    }
  }

  async function loadStats() {
    try {
      const res = await fetch("/api/stats");
      const stats = await res.json();
      renderStats(stats);
    } catch (err) {
      console.error("Stats fetch error", err);
    }
  }

  // ------------------------------------------------------------------------
  // Rendering
  // ------------------------------------------------------------------------
  function renderPresetChips() {
    const container = $("preset-chips");
    container.innerHTML = "";
    state.presets.forEach((p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `preset-chip ${state.routeId === p.route_id ? "is-selected" : ""}`;
      const liveBadgeClass = p.live_bus_count > 0 ? "preset-live-count has-live" : "preset-live-count";
      btn.innerHTML = `
        <span>${escapeHtml(p.route_short_name)} · ${escapeHtml(p.stop_name.split(" ").slice(0, 3).join(" "))}</span>
        <span class="${liveBadgeClass}">${p.live_bus_count} live</span>
      `;
      btn.addEventListener("click", async () => {
        state.userLat = p.user_lat;
        state.userLon = p.user_lon;
        hasFitBoundsForRoute = null;
        $("select-route").value = p.route_id;
        await selectRoute(p.route_id, p.stop_id);
      });
      container.appendChild(btn);
    });
  }

  function renderRouteSelect() {
    const q = ($("route-search").value || "").trim().toLowerCase();
    const liveOnly = $("chk-live-only").checked;
    const select = $("select-route");

    const filtered = state.routes.filter((r) => {
      if (liveOnly && r.live_bus_count === 0) return false;
      if (!q) return true;
      return `${r.route_id} ${r.route_short_name} ${r.route_long_name}`.toLowerCase().includes(q);
    });

    select.innerHTML = "";
    if (!filtered.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No matching routes (try unchecking 'Live now')";
      select.appendChild(opt);
      return;
    }

    filtered.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r.route_id;
      const liveTag = r.live_bus_count > 0 ? ` [${r.live_bus_count} live]` : "";
      opt.textContent = `${r.route_short_name} — ${r.route_long_name}${liveTag}`;
      if (r.route_id === state.routeId) opt.selected = true;
      select.appendChild(opt);
    });
  }

  function renderStopSelect(preferredStopId) {
    const select = $("select-stop");
    select.innerHTML = "";
    if (!state.stops.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No stops found for this route";
      select.appendChild(opt);
      return;
    }

    let chosen = preferredStopId;
    if (!chosen || !state.stops.some((s) => s.stop_id === chosen)) {
      // Pick a sensible mid-route stop (~45% along route) so approaching buses are visible
      chosen = state.stops[Math.min(state.stops.length - 1, Math.floor(state.stops.length * 0.45))].stop_id;
    }
    state.stopId = chosen;

    const stopObj = state.stops.find((s) => s.stop_id === chosen);
    if (stopObj && distanceMeters(state.userLat, state.userLon, stopObj.lat, stopObj.lon) > 2500) {
      state.userLat = Number((stopObj.lat - 0.0018).toFixed(5));
      state.userLon = Number((stopObj.lon - 0.0014).toFixed(5));
    }

    state.stops.forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.stop_id;
      opt.textContent = `#${s.stop_sequence} · ${s.stop_name} (${s.direction_label})`;
      if (s.stop_id === chosen) opt.selected = true;
      select.appendChild(opt);
    });
  }

  function renderEtaResponse(data) {
    const hero = $("hero-card");
    const dec = data.decision;
    const walk = data.walking;
    const weather = data.weather;
    const history = data.history;

    hero.className = "hero-card";
    if (dec.state === "leave_now") {
      hero.classList.add("state-leave_now");
    } else if (dec.severity === "emerald") {
      hero.classList.add("state-emerald");
    } else if (dec.severity === "amber") {
      hero.classList.add("state-amber");
    } else if (dec.severity === "red") {
      hero.classList.add("state-red");
    }

    $("hero-route-code").textContent = data.route.route_short_name;
    $("hero-stop-name").textContent = data.stop.stop_name;
    $("hero-feed-status").textContent =
      data.mode === "replay" ? "REPLAY · PEAK HR" : `LIVE · ${data.generated_at_myt}`;
    $("hero-headline").textContent = dec.headline;
    $("hero-subtext").textContent = dec.subtext;

    const primaryBus = (data.upcoming_buses || []).find((b) => !b.is_stale) || data.upcoming_buses[0];
    const ctxEl = $("hero-context-strip");
    if (primaryBus) {
      ctxEl.textContent = `${primaryBus.license_plate} · ${primaryBus.context_line}`;
      ctxEl.classList.remove("is-hidden");
    } else {
      ctxEl.classList.add("is-hidden");
    }

    // Show "Jump to active live route" button if current route has 0 live buses while other KL routes are active
    const anyLiveRoute = state.routes.find((r) => r.live_bus_count > 0 && r.route_id !== state.routeId);
    $("btn-jump-live").classList.toggle(
      "is-hidden",
      !(data.mode === "live" && data.upcoming_buses.length === 0 && Boolean(anyLiveRoute))
    );

    // Breakdown strip
    const walkExtra = weather.is_raining ? " (rain adjusted)" : "";
    $("fact-walk").textContent = `~${walk.adjusted_walk_min} min walk + 2 min buffer`;
    $("fact-walk-sub").textContent = `${walk.distance_m} m via ${walk.source}${walkExtra}`;

    const tempStr = weather.temperature_c !== null ? `${weather.temperature_c}°C · ` : "";
    $("fact-weather").textContent = weather.umbrella_alert
      ? `☔ ${weather.condition}`
      : `🌤 ${weather.condition}`;
    $("fact-weather-sub").textContent = `${tempStr}${weather.advisory}`;

    $("fact-history").textContent = history.has_sufficient_history
      ? `~${history.median_headway_min} min gap`
      : "Collecting history";
    $("fact-history-sub").textContent = history.summary;

    // Alert stack
    const alertStack = $("alert-stack");
    alertStack.innerHTML = "";
    if (weather.umbrella_alert) {
      addAlertBanner(alertStack, "is-rain", `☔ ${weather.advisory}`);
    }
    if (data.bunching_alert) {
      addAlertBanner(
        alertStack,
        data.bunching_alert.type === "bunching" ? "is-danger" : "is-warn",
        `⚠ ${data.bunching_alert.message}`
      );
    }
    if (data.last_bus && data.last_bus.warn_last_bus) {
      addAlertBanner(
        alertStack,
        "is-warn",
        `🌙 Last-bus warning: Final scheduled Route ${data.route.route_short_name} bus at this stop is ~${data.last_bus.last_bus_time} MYT.`
      );
    }

    // Approaching buses list
    renderBusList(data);
  }

  function addAlertBanner(container, cls, text) {
    const div = document.createElement("div");
    div.className = `alert-banner ${cls}`;
    div.textContent = text;
    container.appendChild(div);
  }

  function renderBusList(data) {
    const list = $("bus-list");
    const buses = data.upcoming_buses || [];
    $("buses-count-label").textContent = `${buses.length} approaching`;

    if (!buses.length) {
      const anyLiveRoute = state.routes.find((r) => r.live_bus_count > 0);
      list.innerHTML = `
        <div class="empty-state">
          <p>
            No live Route <strong>${escapeHtml(data.route.route_short_name)}</strong> buses are currently approaching
            <strong>${escapeHtml(data.stop.stop_name)}</strong>.
            ${data.excluded_buses_count > 0 ? `(${data.excluded_buses_count} bus on route already passed or heading the opposite direction.)` : ""}
          </p>
          <div class="empty-state-actions">
            <button id="btn-inline-replay" class="primary-action-btn" type="button">
              ▶ Watch Recorded Peak-Hour Replay
            </button>
            ${
              anyLiveRoute
                ? `<button id="btn-inline-live" class="secondary-action-btn" type="button">⚡ Switch to live Route ${escapeHtml(anyLiveRoute.route_short_name)} (${anyLiveRoute.live_bus_count} live)</button>`
                : ""
            }
          </div>
        </div>
      `;
      const replayBtn = $("btn-inline-replay");
      if (replayBtn) replayBtn.addEventListener("click", () => setMode(true));
      const liveBtn = $("btn-inline-live");
      if (liveBtn) liveBtn.addEventListener("click", jumpToActiveLiveRoute);
      return;
    }

    list.innerHTML = "";
    buses.forEach((b, idx) => {
      const row = document.createElement("div");
      row.className = `bus-row ${idx === 0 ? "is-primary" : ""}`;

      const tags = [];
      tags.push(
        b.is_replay
          ? '<span class="tag tag-replay">Replay</span>'
          : '<span class="tag tag-live">Live GPS</span>'
      );
      if (b.possible_traffic_delay) {
        tags.push('<span class="tag tag-slow">Slow Traffic</span>');
      }
      if (b.is_stale) {
        tags.push('<span class="tag tag-stale">Stale >3m</span>');
      }

      row.innerHTML = `
        <div class="bus-row-left">
          <div class="bus-plate-line">
            <span class="bus-plate">${escapeHtml(b.license_plate)}</span>
            ${tags.join("")}
          </div>
          <span class="bus-detail">${escapeHtml(b.context_line)}</span>
        </div>
        <div class="bus-eta-box">
          <div class="bus-eta-range">${escapeHtml(b.eta_range_label)}</div>
          <span class="bus-speed mono-label">${b.v_effective_kmh} km/h eff.</span>
        </div>
      `;
      list.appendChild(row);
    });
  }

  function renderErrorState(message) {
    $("hero-headline").textContent = "Connection issue";
    $("hero-subtext").textContent = message;
  }

  function renderStats(stats) {
    $("stat-trips").textContent = String(stats.total_checkins ?? 0);
    $("stat-avg-wait").textContent =
      stats.avg_wait_min !== null && stats.avg_wait_min !== undefined
        ? `${stats.avg_wait_min}m`
        : "—";
    $("stat-saved").textContent = `${Math.round(stats.total_saved_min || 0)}m`;
    $("stat-arrivals").textContent = String(stats.stop_arrivals_logged ?? 0);
    $("stats-snapshots").textContent = `${stats.snapshots_logged ?? 0} GPS pings logged`;
  }

  // ------------------------------------------------------------------------
  // Map Geometry & Markers
  // ------------------------------------------------------------------------
  function drawRouteGeometry(shapes) {
    routePolylineLayer.clearLayers();
    stopDotsLayer.clearLayers();

    const bounds = [];
    shapes.forEach((sh, idx) => {
      if (!sh.coordinates || !sh.coordinates.length) return;
      const poly = L.polyline(sh.coordinates, {
        color: idx === 0 ? "#0057b8" : "#64748b",
        weight: idx === 0 ? 4.5 : 2.5,
        opacity: idx === 0 ? 0.85 : 0.45,
        dashArray: idx === 0 ? null : "6 6",
      });
      poly.addTo(routePolylineLayer);
      sh.coordinates.forEach((c) => bounds.push(c));
    });

    state.stops.forEach((s) => {
      const dot = L.circleMarker([s.lat, s.lon], {
        radius: 4,
        color: "#0057b8",
        fillColor: "#ffffff",
        fillOpacity: 1,
        weight: 2,
      });
      dot.bindTooltip(`${s.stop_name}`, { direction: "top", offset: [0, -6] });
      dot.on("click", () => {
        state.stopId = s.stop_id;
        $("select-stop").value = s.stop_id;
        highlightTargetStop();
        refreshEta();
      });
      dot.addTo(stopDotsLayer);
    });

    if (bounds.length && hasFitBoundsForRoute !== state.routeId) {
      map.fitBounds(bounds, { padding: [26, 26], maxZoom: 15 });
      hasFitBoundsForRoute = state.routeId;
    }
  }

  function highlightTargetStop() {
    const stopObj = state.stops.find((s) => s.stop_id === state.stopId);
    if (!stopObj) return;

    if (targetStopMarker) map.removeLayer(targetStopMarker);
    targetStopMarker = L.marker([stopObj.lat, stopObj.lon], {
      icon: L.divIcon({
        className: "",
        html: '<div class="target-stop-badge"></div>',
        iconSize: [16, 16],
        iconAnchor: [8, 8],
      }),
      zIndexOffset: 500,
    })
      .bindPopup(`<strong>Boarding Stop</strong><br/>${escapeHtml(stopObj.stop_name)}`)
      .addTo(map);

    drawUserMarkerAndWalkLine(stopObj);
  }

  function drawUserMarkerAndWalkLine(stopObj) {
    if (userMarker) map.removeLayer(userMarker);
    userMarker = L.marker([state.userLat, state.userLon], {
      draggable: true,
      icon: L.divIcon({
        className: "",
        html: '<div class="user-pin-badge"></div>',
        iconSize: [16, 16],
        iconAnchor: [8, 8],
      }),
      zIndexOffset: 600,
    })
      .bindTooltip("Your starting point (drag to adjust)", { direction: "top" })
      .addTo(map);

    userMarker.on("dragend", () => {
      const pos = userMarker.getLatLng();
      setUserLocation(pos.lat, pos.lng, "Dragged pin");
    });

    walkLineLayer.clearLayers();
    if (stopObj) {
      L.polyline(
        [
          [state.userLat, state.userLon],
          [stopObj.lat, stopObj.lon],
        ],
        {
          color: "#ea580c",
          weight: 3,
          dashArray: "5 7",
          opacity: 0.85,
        }
      ).addTo(walkLineLayer);
    }
  }

  function updateBusMarkers(data) {
    busMarkersLayer.clearLayers();
    const upcomingById = new Map((data.upcoming_buses || []).map((b) => [b.vehicle_id, b]));

    (data.all_route_vehicles || []).forEach((v) => {
      const up = upcomingById.get(v.vehicle_id);
      const label = up ? `${data.route.route_short_name} · ${up.eta_range_label}` : v.license_plate;
      const cls = v.is_replay ? "bus-marker-badge is-replay" : "bus-marker-badge";
      const marker = L.marker([v.lat, v.lon], {
        icon: L.divIcon({
          className: "bus-marker-wrapper",
          html: `<div class="${cls}">${escapeHtml(label)}</div>`,
          iconSize: [110, 24],
          iconAnchor: [55, 12],
        }),
        zIndexOffset: 800,
      });
      const popupText = up
        ? `<strong>${escapeHtml(v.license_plate)}</strong><br/>${escapeHtml(up.context_line)}<br/>Effective speed: ${up.v_effective_kmh} km/h`
        : `<strong>${escapeHtml(v.license_plate)}</strong><br/>On route (passed stop or opposite direction)`;
      marker.bindPopup(popupText);
      marker.addTo(busMarkersLayer);
    });
  }

  function recenterMap() {
    const stopObj = state.stops.find((s) => s.stop_id === state.stopId);
    if (stopObj) {
      map.fitBounds(
        [
          [state.userLat, state.userLon],
          [stopObj.lat, stopObj.lon],
        ],
        { padding: [60, 60], maxZoom: 15 }
      );
    }
  }

  // ------------------------------------------------------------------------
  // Interactive Actions (Mode, GPS, Active Route Jump, Alerts, Check-ins)
  // ------------------------------------------------------------------------
  function setMode(isReplay) {
    state.demoMode = isReplay;
    $("btn-mode-live").classList.toggle("is-active", !isReplay);
    $("btn-mode-replay").classList.toggle("is-active", isReplay);
    $("replay-bar").classList.toggle("is-hidden", !isReplay);

    if (state.replayTimer) {
      clearInterval(state.replayTimer);
      state.replayTimer = null;
    }

    if (isReplay) {
      updateReplayTickLabel();
      state.replayTimer = setInterval(() => {
        if (!state.demoMode || !state.replayPlaying) return;
        state.replayTick = (state.replayTick + 1) % 48;
        $("replay-scrubber").value = String(state.replayTick);
        updateReplayTickLabel();
        refreshEta();
      }, 2800);
    }

    refreshEta();
  }

  function updateReplayTickLabel() {
    const totalSec = state.replayTick * 15;
    const m = Math.floor(totalSec / 60);
    const s = totalSec % 60;
    $("replay-tick-label").textContent = `T+${m}m ${String(s).padStart(2, "0")}s`;
  }

  function setUserLocation(lat, lon, sourceLabel) {
    state.userLat = Number(lat.toFixed(5));
    state.userLon = Number(lon.toFixed(5));
    $("user-coord-hint").textContent = `Starting point (${sourceLabel}): ${state.userLat}, ${state.userLon}`;
    const stopObj = state.stops.find((s) => s.stop_id === state.stopId);
    drawUserMarkerAndWalkLine(stopObj);
    refreshEta();
  }

  function requestUserGPS() {
    if (!navigator.geolocation) {
      $("user-coord-hint").textContent =
        "Browser geolocation unavailable — click anywhere on the map to set your starting point.";
      return;
    }
    $("btn-gps-locate").textContent = "Locating…";
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        $("btn-gps-locate").textContent = "📍 GPS Active";
        setUserLocation(pos.coords.latitude, pos.coords.longitude, "Live GPS");
        recenterMap();
      },
      () => {
        $("btn-gps-locate").textContent = "📍 Use my GPS";
        $("user-coord-hint").textContent =
          "GPS permission denied — no problem! Click anywhere on the map or pick a preset landmark.";
      },
      { enableHighAccuracy: true, timeout: 7000 }
    );
  }

  async function jumpToActiveLiveRoute() {
    const active = state.routes.find((r) => r.live_bus_count > 0 && r.route_id !== state.routeId)
      || state.routes.find((r) => r.live_bus_count > 0);
    if (!active) return;
    if (state.demoMode) setMode(false);
    hasFitBoundsForRoute = null;
    $("select-route").value = active.route_id;
    await selectRoute(active.route_id, null);
  }

  async function toggleWebWatch() {
    state.webWatchEnabled = !state.webWatchEnabled;
    const btn = $("btn-watch-web");
    btn.classList.toggle("is-watching", state.webWatchEnabled);

    if (state.webWatchEnabled) {
      btn.textContent = "🔔 Watching (Leave-Now Alerts ON)";
      if ("Notification" in window && Notification.permission === "default") {
        try {
          await Notification.requestPermission();
        } catch (_) {}
      }
      if (state.lastEtaResponse) maybeFireWebNotification(state.lastEtaResponse);
    } else {
      btn.textContent = "🔔 Alert me when to leave";
      state.lastNotifiedKey = null;
    }
  }

  function maybeFireWebNotification(data) {
    if (!state.webWatchEnabled) return;
    const st = data.decision?.state;
    if (st !== "get_ready" && st !== "leave_now") return;
    const bus = (data.upcoming_buses || []).find((b) => !b.is_stale);
    if (!bus) return;
    const key = `${bus.trip_id}:${st}`;
    if (state.lastNotifiedKey === key) return;
    state.lastNotifiedKey = key;

    if ("Notification" in window && Notification.permission === "granted") {
      new Notification(`JomBas · Route ${data.route.route_short_name}`, {
        body: `${data.decision.headline} (${bus.context_line})`,
      });
    }
  }

  async function submitCheckin(outcome) {
    const waitVal = Number($("input-wait-min").value);
    const primaryBus = state.lastEtaResponse?.upcoming_buses?.[0];
    const preset = state.presets.find((p) => p.route_id === state.routeId);

    try {
      const res = await fetch("/api/checkins", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          user_id: "web-commuter",
          route_id: state.routeId,
          stop_id: state.stopId,
          trip_id: primaryBus ? primaryBus.trip_id : null,
          outcome,
          wait_min: outcome === "caught" && !Number.isNaN(waitVal) ? waitVal : null,
          typical_headway_min: preset ? preset.typical_headway_min : 20,
        }),
      });
      const data = await res.json();
      if (data.stats) renderStats(data.stats);
      $("checkin-feedback").textContent =
        outcome === "caught"
          ? `✓ Logged! Saved ~${data.checkin?.estimated_saved_min ?? 0} min vs typical KL wait.`
          : "Logged as missed — thank you for calibrating commute reliability.";
    } catch (err) {
      $("checkin-feedback").textContent = "Could not save check-in right now.";
    }
  }

  function startAutoRefresh() {
    if (state.autoPollTimer) clearInterval(state.autoPollTimer);
    state.autoPollTimer = setInterval(() => {
      if (!state.demoMode) {
        refreshEta();
        loadStats();
      }
    }, 15000);
  }

  // ------------------------------------------------------------------------
  // Utilities
  // ------------------------------------------------------------------------
  function distanceMeters(lat1, lon1, lat2, lon2) {
    const R = 6371000;
    const dLat = ((lat2 - lat1) * Math.PI) / 180;
    const dLon = ((lon2 - lon1) * Math.PI) / 180;
    const a =
      Math.sin(dLat / 2) ** 2 +
      Math.cos((lat1 * Math.PI) / 180) *
        Math.cos((lat2 * Math.PI) / 180) *
        Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  document.addEventListener("DOMContentLoaded", init);
})();
