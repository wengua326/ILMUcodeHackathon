/* ==========================================================================
   JomBas — Frontend Commute Controller & Interactive Leaflet Map
   Trip Planner: destination search, departure time, loop-aware boarding stop,
   road-following walking polylines.
   ========================================================================== */

(() => {
  const state = {
    routeId: "30000016",
    stopId: "12000802",
    userLat: 3.1282,
    userLon: 101.6512,
    demoMode: false,
    replayTick: 0,
    replayPlaying: true,
    simulateRain: false,
    // Trip planner state
    destination: null, // {type: 'stop'|'place', stop_id?, lat?, lon?, name}
    departMode: "now", // 'now' | 'at'
    departTime: "08:30",
    activePresetId: null,
    // Missed-Bus Rescue state
    altPanelOpen: false,
    altPanelAutoShown: false,
    lastAltResponse: null,
    routes: [],
    presets: [],
    stops: [],
    lastEtaResponse: null,
    lastPlanResponse: null,
    autoPollTimer: null,
    replayTimer: null,
    destSearchTimer: null,
    hasFitBoundsForRoute: null,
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
  let destMarker = null;
  let walkFromAlightLayer = null;

  // ------------------------------------------------------------------------
  // Initialization
  // ------------------------------------------------------------------------
  async function init() {
    initMap();
    bindEvents();
    await Promise.all([loadPresets(), loadRoutes()]);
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
    walkFromAlightLayer = L.layerGroup().addTo(map);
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

    $("btn-gps-locate").addEventListener("click", requestUserGPS);
    $("btn-recenter").addEventListener("click", recenterMap);
    $("btn-jump-live").addEventListener("click", jumpToActiveLiveRoute);
    $("btn-missed-bus").addEventListener("click", toggleAlternativesPanel);
    $("btn-close-alt").addEventListener("click", () => setAlternativesPanel(false, true));

    $("route-search").addEventListener("input", renderRouteSelect);
    $("chk-live-only").addEventListener("change", renderRouteSelect);

    $("select-route").addEventListener("change", async (e) => {
      const rid = e.target.value;
      if (rid) {
        state.hasFitBoundsForRoute = null;
        await selectRoute(rid, null);
      }
    });

    $("select-stop").addEventListener("change", (e) => {
      const sid = e.target.value;
      if (sid) {
        state.stopId = sid;
        highlightTargetStop();
        refreshEta();
      }
    });

    // --- Trip planner: destination search ---
    $("dest-search").addEventListener("input", (e) => {
      const q = e.target.value.trim();
      if (state.destination && state.destination.sourceInput !== q) {
        clearDestination(false);
      }
      if (state.destSearchTimer) clearTimeout(state.destSearchTimer);
      if (q.length < 2) {
        hideDestResults();
        return;
      }
      state.destSearchTimer = setTimeout(() => searchDestinations(q), 300);
    });

    $("btn-clear-dest").addEventListener("click", () => {
      $("dest-search").value = "";
      clearDestination(true);
      $("dest-search").focus();
    });

    // --- Trip planner: departure time ---
    $("btn-depart-now").addEventListener("click", () => setDepartMode("now"));
    $("depart-chk").addEventListener("change", (e) => {
      setDepartMode(e.target.checked ? "at" : "now");
    });
    $("depart-time-input").addEventListener("change", (e) => {
      if (e.target.value) {
        state.departTime = e.target.value;
        setDepartMode("at");
      }
    });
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
    try {
      // Fetch the plan first: it auto-detects the best boarding stop for the
      // user's location, so /api/eta should use the resolved stop (not a stale one).
      const planRes = await fetchPlan();
      if (planRes && planRes.boarding_stop && planRes.boarding_stop.stop_id !== state.stopId) {
        state.stopId = planRes.boarding_stop.stop_id;
        $("select-stop").value = planRes.boarding_stop.stop_id;
      }

      const params = new URLSearchParams({
        route_id: state.routeId,
        stop_id: state.stopId,
        user_lat: String(state.userLat),
        user_lon: String(state.userLon),
        demo_mode: String(state.demoMode),
        replay_tick: String(state.replayTick),
        simulate_rain: String(state.simulateRain),
      });
      const etaRes = await fetch(`/api/eta?${params.toString()}`);
      if (!etaRes.ok) throw new Error(`HTTP ${etaRes.status}`);
      const data = await etaRes.json();
      state.lastEtaResponse = data;
      renderEtaResponse(data);
      updateBusMarkers(data);
      if (planRes) {
        state.lastPlanResponse = planRes;
        renderPlan(planRes);
      } else {
        state.lastPlanResponse = null;
        $("plan-summary").classList.add("is-hidden");
      }
      // Missed-Bus Rescue: auto-show on too_late / long wait / no buses;
      // keep the panel fresh while it is open
      maybeAutoShowAlternatives(data, planRes);
      if (state.altPanelOpen) refreshAlternatives();
    } catch (err) {
      if (err && err.message && /HTTP \d+/.test(err.message)) {
        // Server responded with an error status (e.g. HTTP 404 unknown route) —
        // the backend is reachable; the request itself was rejected.
        console.error(`ETA HTTP error: ${err.message} for route ${state.routeId}`);
      } else if (err instanceof TypeError) {
        // fetch() throws TypeError on network failure / timeout — server unreachable.
        console.error("ETA network error: server unreachable or timed out", err);
      } else {
        console.error("ETA fetch error", err);
      }
      renderErrorState("Temporary timeout contacting ETA engine. Retrying shortly…");
    }
  }

  function fetchPlan() {
    const params = new URLSearchParams({
      route_id: state.routeId,
      user_lat: String(state.userLat),
      user_lon: String(state.userLon),
      depart_time: state.departMode === "now" ? "now" : state.departTime,
      demo_mode: String(state.demoMode),
      replay_tick: String(state.replayTick),
      simulate_rain: String(state.simulateRain),
    });
    if (state.destination) {
      if (state.destination.type === "stop") {
        params.set("dest_stop_id", state.destination.stop_id);
      } else {
        params.set("dest_lat", String(state.destination.lat));
        params.set("dest_lon", String(state.destination.lon));
        if (state.destination.name) params.set("dest_name", state.destination.name);
      }
    }
    return fetch(`/api/plan?${params.toString()}`)
      .then((res) => (res.ok ? res.json() : null))
      .catch(() => null);
  }

  // ------------------------------------------------------------------------
  // Destination search (route stops + Nominatim geocoding)
  // ------------------------------------------------------------------------
  async function searchDestinations(q) {
    const qLower = q.toLowerCase();
    // 1. Instant local matches from this route's stops
    const localMatches = state.stops
      .filter((s) => s.stop_name.toLowerCase().includes(qLower))
      .slice(0, 4)
      .map((s) => ({
        type: "stop",
        stop_id: s.stop_id,
        name: s.stop_name,
        sub: "Route stop",
        lat: s.lat,
        lon: s.lon,
      }));

    // 2. Popular landmark aliases (aligned with T815 stop locations)
    const landmarks = [
      { name: "MRT Phileo Damansara", lat: 3.129, lon: 101.6435 },
      { name: "Fakulti Sains Komputer UM", lat: 3.1282, lon: 101.6512 },
      { name: "Perpustakaan UM", lat: 3.1273, lon: 101.6536 },
      { name: "Pusat Sukan UM", lat: 3.1247, lon: 101.6519 },
      { name: "Kolej Kediaman 1 / 4 / 5 / 10 UM", lat: 3.1252, lon: 101.6566 },
      { name: "Eastin Hotel", lat: 3.1283, lon: 101.6429 },
      { name: "MAHSA University", lat: 3.1197, lon: 101.6428 },
      { name: "UIA PJ (Tiara Damansara)", lat: 3.1268, lon: 101.6378 },
      { name: "Tiara Damansara", lat: 3.1268, lon: 101.6378 },
    ];
    const landmarkMatches = landmarks
      .filter((l) => l.name.toLowerCase().includes(qLower))
      .slice(0, 2)
      .map((l) => ({ type: "place", name: l.name, sub: "Popular landmark", lat: l.lat, lon: l.lon }));

    // 3. Free-text geocode via backend Nominatim proxy (KL/PJ bounded)
    let geoMatches = [];
    try {
      const res = await fetch(`/api/geocode?q=${encodeURIComponent(q)}&limit=5`);
      if (res.ok) {
        const data = await res.json();
        geoMatches = (data.results || []).map((g) => ({
          type: "place",
          name: g.name,
          sub: "KL place (OSM)",
          lat: g.lat,
          lon: g.lon,
        }));
      }
    } catch (err) {
      console.error("Geocode error", err);
    }

    const seen = new Set();
    const results = [...localMatches, ...landmarkMatches, ...geoMatches]
      .filter((r) => (r.type === "stop" ? true : true))
      .filter((r) => {
        const key = `${r.name}|${r.lat}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .slice(0, 7);

    renderDestResults(results, q);
  }

  function renderDestResults(results, q) {
    const box = $("dest-results");
    if (!results.length) {
      hideDestResults();
      return;
    }
    box.innerHTML = "";
    results.forEach((r) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = `dest-result-item is-${r.type}`;
      item.innerHTML = `
        <span class="dest-name">${escapeHtml(r.name)}</span>
        <span class="dest-sub">${escapeHtml(r.sub)}</span>
      `;
      item.addEventListener("click", () => chooseDestination(r, q));
      box.appendChild(item);
    });
    box.classList.remove("is-hidden");
  }

  function hideDestResults() {
    $("dest-results").classList.add("is-hidden");
  }

  function chooseDestination(r, sourceQuery) {
    state.destination = { ...r, sourceInput: sourceQuery };
    $("dest-search").value = r.name;
    $("btn-clear-dest").classList.remove("is-hidden");
    hideDestResults();
    drawDestinationMarker();
    refreshEta();
  }

  function clearDestination(refocus) {
    state.destination = null;
    $("btn-clear-dest").classList.add("is-hidden");
    if (destMarker) {
      map.removeLayer(destMarker);
      destMarker = null;
    }
    walkFromAlightLayer.clearLayers();
    $("plan-summary").classList.add("is-hidden");
    if (refocus) refreshEta();
  }

  function drawDestinationMarker() {
    if (!state.destination) return;
    if (destMarker) map.removeLayer(destMarker);
    const pos = [state.destination.lat, state.destination.lon];
    destMarker = L.marker(pos, {
      icon: L.divIcon({
        className: "",
        html: '<div class="dest-pin-badge"></div>',
        iconSize: [16, 16],
        iconAnchor: [8, 8],
      }),
      zIndexOffset: 700,
    })
      .bindTooltip(`Destination: ${state.destination.name}`, { direction: "top" })
      .addTo(map);
    map.panTo(pos, { animate: true });
  }

  // ------------------------------------------------------------------------
  // Departure time controls
  // ------------------------------------------------------------------------
  function setDepartMode(mode) {
    state.departMode = mode;
    $("btn-depart-now").classList.toggle("is-active", mode === "now");
    $("depart-chk").checked = mode === "at";
    $("depart-time-input").disabled = mode !== "at";
    refreshEta();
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
      // All T815 presets share a route_id; highlight by preset id, not route match
      btn.className = `preset-chip ${state.activePresetId === p.id ? "is-selected" : ""}`;
      const liveBadgeClass = p.live_bus_count > 0 ? "preset-live-count has-live" : "preset-live-count";
      btn.innerHTML = `
        <span>${escapeHtml(p.route_short_name)} · ${escapeHtml(p.stop_name.split(" ").slice(0, 3).join(" "))}</span>
        <span class="${liveBadgeClass}">${p.live_bus_count} live</span>
      `;
      btn.addEventListener("click", async () => {
        state.activePresetId = p.id;
        state.userLat = p.user_lat;
        state.userLon = p.user_lon;
        state.hasFitBoundsForRoute = null;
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

    // With a destination set, the plan headline replaces the raw decision headline
    const hasPlan = state.lastPlanResponse !== null;
    $("hero-headline").textContent = hasPlan ? state.lastPlanResponse.headline : dec.headline;
    $("hero-subtext").textContent = hasPlan ? state.lastPlanResponse.reason : dec.subtext;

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

  function renderPlan(plan) {
    const summary = $("plan-summary");
    const itineraryBox = $("plan-itinerary");
    const nudgeEl = $("plan-nudge");
    const match = plan.match || {};

    itineraryBox.innerHTML = "";
    (plan.itinerary || []).forEach((step) => {
      const row = document.createElement("div");
      row.className = `plan-step plan-step-${step.step}`;
      const badge =
        step.step === "walk"
          ? "🚶"
          : step.step === "ride"
            ? "🚌"
            : step.step === "walk_final"
              ? "🚶"
              : "🏁";
      const durLabel = step.duration_min !== null && step.duration_min !== undefined ? ` · ${step.duration_min} min` : "";
      row.innerHTML = `
        <span class="plan-step-icon" aria-hidden="true">${badge}</span>
        <span class="plan-step-label">${escapeHtml(step.label)}${durLabel}</span>
      `;
      itineraryBox.appendChild(row);
    });

    // Bus departure match line with honest Live GPS / Replay / Scheduled badge
    if (match.bus_arrival_myt) {
      const row = document.createElement("div");
      row.className = "plan-step plan-step-bus";
      const matchType = match.match_type || "Live GPS";
      const badgeCls =
        matchType === "Live GPS"
          ? "tag-live"
          : matchType.includes("Replay")
            ? "tag-replay"
            : "tag-scheduled";
      row.innerHTML = `
        <span class="plan-step-icon" aria-hidden="true">⏱</span>
        <span class="plan-step-label">
          Bus ${escapeHtml(match.license_plate || "scheduled")} at ${escapeHtml(match.bus_arrival_myt)}
          <span class="tag ${badgeCls}">${escapeHtml(matchType)}</span>
        </span>
        <span class="plan-step-wait">wait ~${match.stop_wait_min ?? "?"} min</span>
      `;
      itineraryBox.appendChild(row);
    }

    if (match.nudge) {
      nudgeEl.textContent = `💡 ${match.nudge}`;
      nudgeEl.classList.remove("is-hidden");
    } else {
      nudgeEl.classList.add("is-hidden");
    }

    // Single arrival line: only add the frontend row when the backend itinerary
    // did not already include one (it appends {"step": "arrive"} itself).
    const backendHasArrive = (plan.itinerary || []).some((s) => s.step === "arrive");
    if (plan.arrival_myt && !backendHasArrive) {
      const arriveRow = document.createElement("div");
      arriveRow.className = "plan-step plan-step-arrive is-strong";
      arriveRow.innerHTML = `
        <span class="plan-step-icon" aria-hidden="true">🏁</span>
        <span class="plan-step-label">Arrive at destination ~${escapeHtml(plan.arrival_myt)} MYT</span>
      `;
      itineraryBox.appendChild(arriveRow);
    }

    summary.classList.remove("is-hidden");

    // Update hero headline/subtext with plan data
    if (plan.headline) $("hero-headline").textContent = plan.headline;
    if (plan.reason) $("hero-subtext").textContent = plan.reason;

    // Update boarding stop marker + walk polyline from the plan
    if (plan.boarding_stop) {
      state.stopId = plan.boarding_stop.stop_id;
      $("select-stop").value = plan.boarding_stop.stop_id;
      highlightTargetStopFromPlan(plan);
    }
    drawWalkGeometryFromPlan(plan);
  }

  // ------------------------------------------------------------------------
  // Missed-Bus Rescue Panel (Next T815 vs UM Shuttle vs Estimated GrabCar)
  // ------------------------------------------------------------------------
  function toggleAlternativesPanel() {
    setAlternativesPanel(!state.altPanelOpen, false);
  }

  function setAlternativesPanel(open, userClosed) {
    state.altPanelOpen = open;
    if (userClosed) state.altPanelAutoShown = true; // respect manual close
    $("alternatives-panel").classList.toggle("is-hidden", !open);
    $("btn-missed-bus").classList.toggle("is-on", open);
    if (open) refreshAlternatives();
  }

  async function refreshAlternatives() {
    const params = new URLSearchParams({
      route_id: state.routeId,
      user_lat: String(state.userLat),
      user_lon: String(state.userLon),
      depart_time: state.departMode === "now" ? "now" : state.departTime,
      demo_mode: String(state.demoMode),
      replay_tick: String(state.replayTick),
      simulate_rain: String(state.simulateRain),
    });
    if (state.destination) {
      if (state.destination.type === "stop") {
        params.set("dest_stop_id", state.destination.stop_id);
      } else {
        params.set("dest_lat", String(state.destination.lat));
        params.set("dest_lon", String(state.destination.lon));
        if (state.destination.name) params.set("dest_name", state.destination.name);
      }
    }
    // Pass the current primary bus as the missed trip so the engine skips it
    const primaryBus = state.lastEtaResponse?.upcoming_buses?.[0];
    if (primaryBus && primaryBus.trip_id) {
      params.set("missed_trip_id", primaryBus.trip_id);
    }

    try {
      const res = await fetch(`/api/alternatives?${params.toString()}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      state.lastAltResponse = data;
      renderAlternatives(data);
    } catch (err) {
      console.error("Alternatives fetch error", err);
    }
  }

  // Auto-show the panel when the commuter missed the bus or faces a long wait
  function maybeAutoShowAlternatives(etaData, planData) {
    if (!state.altPanelOpen && !state.altPanelAutoShown) {
      const decisionState = etaData?.decision?.state;
      const stopWaitMin = planData?.match?.stop_wait_min;
      const noBuses = (etaData?.upcoming_buses || []).length === 0;
      const longWait = typeof stopWaitMin === "number" && stopWaitMin > 20;
      if (decisionState === "too_late" || longWait || noBuses) {
        state.altPanelAutoShown = true;
        setAlternativesPanel(true, false);
      }
    }
  }

  function renderAlternatives(data) {
    const cardsBox = $("alt-cards");
    const destNote = $("alt-dest-note");
    cardsBox.innerHTML = "";

    const nextBus = data.next_bus || {};
    const umBus = data.um_bus || {};
    const grab = data.grab || {};
    const hasDest = data.has_destination;

    // Fastest / Cheapest tags
    const options = [];
    if (nextBus.available) options.push({ key: "bus", ts: nextBus.eta_destination_ts, cost: nextBus.cost_rm });
    if (umBus.available) options.push({ key: "um", ts: umBus.eta_destination_ts, cost: umBus.cost_rm });
    if (grab.available) options.push({ key: "grab", ts: grab.eta_destination_ts, cost: grab.cost_rm });
    const fastestKey = options.length > 1
      ? options.reduce((a, b) => (a.ts <= b.ts ? a : b)).key
      : null;
    const cheapestKey = options.length > 1
      ? options.reduce((a, b) => (a.cost <= b.cost ? a : b)).key
      : null;

    // --- Card 1: Next T815 Bus ---
    cardsBox.appendChild(
      buildAltCard({
        key: "bus",
        icon: "🚌",
        title: "Next Bus (T815 route)",
        badge: nextBus.source_badge || "Scheduled · Rapid KL Timetable",
        badgeCls: badgeClassFor(nextBus.source_badge),
        fastest: fastestKey === "bus",
        cheapest: cheapestKey === "bus",
        available: nextBus.available,
        unavailableReason: nextBus.reason,
        rows: nextBus.available
          ? [
              `${nextBus.license_plate || "Scheduled departure"} at ${nextBus.bus_arrival_myt}`,
              `Wait ~${nextBus.wait_min} min · board ${nextBus.boarding_stop}`,
              `Arrive ~${nextBus.eta_destination_myt} · Leave ${nextBus.optimal_leave_myt}`,
            ]
          : [],
        fareLabel: nextBus.fare_label,
      })
    );

    // --- Card 2: UM Shuttle ---
    cardsBox.appendChild(
      buildAltCard({
        key: "um",
        icon: "🏫",
        title: umBus.available ? `UM Shuttle Route ${umBus.route_code}` : "UM Shuttle Bus",
        badge: "UM Shuttle Schedule · Free",
        badgeCls: "tag-um",
        fastest: fastestKey === "um",
        cheapest: cheapestKey === "um",
        available: umBus.available,
        unavailableReason: umBus.reason || (hasDest ? null : "Enter a destination to check the UM Shuttle"),
        rows: umBus.available
          ? [
              `Board ${umBus.boarding_stop} (${umBus.walk_min} min walk)`,
              `${umBus.wait_label} · ride ${umBus.ride_min} min`,
              `Arrive ~${umBus.eta_destination_myt}`,
            ]
          : [],
        fareLabel: umBus.fare_label,
      })
    );

    // --- Card 3: GrabCar (Estimated) ---
    cardsBox.appendChild(
      buildAltCard({
        key: "grab",
        icon: "🚕",
        title: "GrabCar",
        badge: "Estimated",
        badgeCls: "tag-estimated",
        fastest: fastestKey === "grab",
        cheapest: cheapestKey === "grab",
        available: grab.available,
        unavailableReason: grab.reason || (hasDest ? null : "Enter a destination for a Grab estimate"),
        rows: grab.available
          ? [
              `${grab.drive_min} min drive · ${grab.distance_km} km`,
              `Pickup ${grab.pickup_min_label} · arrive ~${grab.eta_destination_myt}`,
              grab.surge_note,
            ]
          : [],
        fareLabel: grab.price_range_label,
        actionUrl: grab.open_grab_url,
        actionLabel: "Open Grab ↗",
      })
    );

    destNote.classList.toggle("is-hidden", hasDest);
  }

  function badgeClassFor(sourceBadge) {
    if (!sourceBadge) return "tag-scheduled";
    if (sourceBadge === "Live GPS") return "tag-live";
    if (sourceBadge.includes("Replay")) return "tag-replay";
    if (sourceBadge.includes("UM Shuttle")) return "tag-um";
    return "tag-scheduled";
  }

  function buildAltCard(opts) {
    const card = document.createElement("div");
    card.className = `alt-card ${opts.available ? "" : "is-unavailable"}`;
    const tagBadges = [];
    if (opts.fastest) tagBadges.push('<span class="alt-tag is-fastest">Fastest</span>');
    if (opts.cheapest) tagBadges.push('<span class="alt-tag is-cheapest">Cheapest</span>');

    const rowsHtml = (opts.rows || [])
      .map((r) => `<span class="alt-row">${escapeHtml(r)}</span>`)
      .join("");

    card.innerHTML = `
      <div class="alt-card-head">
        <span class="alt-icon" aria-hidden="true">${opts.icon}</span>
        <span class="alt-title">${opts.title}</span>
        <span class="tag ${opts.badgeCls}">${escapeHtml(opts.badge)}</span>
      </div>
      ${tagBadges.length ? `<div class="alt-tag-row">${tagBadges.join("")}</div>` : ""}
      ${
        opts.available
          ? `<div class="alt-rows">${rowsHtml}</div>
             ${opts.fareLabel ? `<div class="alt-fare">${escapeHtml(opts.fareLabel)}</div>` : ""}
             ${
               opts.actionUrl
                 ? `<a class="alt-action-btn" href="${escapeHtml(opts.actionUrl)}" target="_blank" rel="noopener">${escapeHtml(opts.actionLabel)}</a>`
                 : ""
             }`
          : `<div class="alt-rows"><span class="alt-reason">${escapeHtml(opts.unavailableReason || "Not available")}</span></div>`
      }
    `;
    return card;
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

    if (bounds.length && state.hasFitBoundsForRoute !== state.routeId) {
      map.fitBounds(bounds, { padding: [26, 26], maxZoom: 15 });
      state.hasFitBoundsForRoute = state.routeId;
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

    drawUserMarkerAndWalkLine();
  }

  function highlightTargetStopFromPlan(plan) {
    const bs = plan.boarding_stop;
    if (targetStopMarker) map.removeLayer(targetStopMarker);
    targetStopMarker = L.marker([bs.lat, bs.lon], {
      icon: L.divIcon({
        className: "",
        html: '<div class="target-stop-badge"></div>',
        iconSize: [16, 16],
        iconAnchor: [8, 8],
      }),
      zIndexOffset: 500,
    })
      .bindPopup(`<strong>Boarding Stop</strong><br/>${escapeHtml(bs.stop_name)}`)
      .addTo(map);
  }

  function drawUserMarkerAndWalkLine() {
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
    // Walk geometry is redrawn by drawWalkGeometryFromPlan() on each plan refresh
  }

  function drawWalkGeometryFromPlan(plan) {
    walkLineLayer.clearLayers();
    walkFromAlightLayer.clearLayers();

    const walk = plan.walk_to_board;
    if (walk && walk.walk_geometry && walk.walk_geometry.length >= 2) {
      // Road-following dashed orange polyline (real OSRM foot geometry)
      L.polyline(walk.walk_geometry, {
        color: "#ea580c",
        weight: 3.5,
        dashArray: "5 7",
        opacity: 0.9,
      }).addTo(walkLineLayer);
    }

    const walkAlight = plan.walk_from_alight;
    if (walkAlight && walkAlight.walk_geometry && walkAlight.walk_geometry.length >= 2) {
      // Road-following dashed emerald polyline from alighting stop to destination
      L.polyline(walkAlight.walk_geometry, {
        color: "#059669",
        weight: 3.5,
        dashArray: "5 7",
        opacity: 0.9,
      }).addTo(walkFromAlightLayer);
    }
  }

  function updateBusMarkers(data) {
    busMarkersLayer.clearLayers();
    const upcomingById = new Map((data.upcoming_buses || []).map((b) => [b.vehicle_id, b]));

    (data.all_route_vehicles || []).forEach((v) => {
      const up = upcomingById.get(v.vehicle_id);
      // Clean compact circular bus icon — color by role, details only on click
      const marker = L.marker([v.lat, v.lon], {
        icon: L.divIcon({
          className: "",
          html: busIconHtml(v.is_replay, Boolean(up)),
          iconSize: [30, 30],
          iconAnchor: [15, 15],
          popupAnchor: [0, -16],
        }),
        zIndexOffset: 800,
      });
      marker.bindPopup(busPopupHtml(data, v, up));
      marker.addTo(busMarkersLayer);
    });
  }

  // Crisp inline SVG bus glyph inside a 30x30 circular marker (no text on icon)
  function busIconHtml(isReplay, isApproaching) {
    const cls = isReplay
      ? "bus-icon-marker is-replay"
      : isApproaching
        ? "bus-icon-marker is-live"
        : "bus-icon-marker is-muted";
    return `<div class="${cls}">
      <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
        <path fill="#ffffff" d="M6 2c-1.1 0-2 .9-2 2v12c0 .9.6 1.6 1.4 1.9L4 21l1.5.6L7 18h10l1.5 3.6L20 21l-.4-3.1c.8-.3 1.4-1 1.4-1.9V4c0-1.1-.9-2-2-2H6zm-1 4h14v5H5V6zm2.5 8.5c.8 0 1.5.7 1.5 1.5s-.7 1.5-1.5 1.5S6 16.8 6 16s.7-1.5 1.5-1.5zm9 0c.8 0 1.5.7 1.5 1.5s-.7 1.5-1.5 1.5-1.5-.7-1.5-1.5.7-1.5 1.5-1.5z"/>
      </svg>
    </div>`;
  }

  // Structured popup card shown only when the user clicks a bus icon
  function busPopupHtml(data, v, up) {
    const routeName = data.route ? data.route.route_short_name : "";
    const badge = v.is_replay
      ? '<span class="tag tag-replay">Replay</span>'
      : up
        ? '<span class="tag tag-live">Live GPS</span>'
        : '<span class="tag tag-muted">Passed</span>';
    const header = `<div class="bus-popup-head">
        <span class="bus-popup-route">${escapeHtml(routeName)}</span>
        <span class="bus-popup-plate">${escapeHtml(v.license_plate)}</span>
        ${badge}
      </div>`;
    if (up) {
      const rows = [
        `${up.eta_range_label} · ${up.stops_away} stop${up.stops_away === 1 ? "" : "s"} away · ${up.distance_remaining_km} km`,
        `${up.v_effective_kmh} km/h effective speed`,
        `GPS updated ${up.ping_age_sec}s ago`,
      ]
        .map((r) => `<div class="bus-popup-row">${escapeHtml(r)}</div>`)
        .join("");
      return `${header}<div class="bus-popup-body">${rows}</div>`;
    }
    const ageSec = Math.max(0, Math.round((Date.now() / 1000) - v.timestamp));
    return `${header}<div class="bus-popup-body">
      <div class="bus-popup-row">On route (passed boarding stop or different direction)</div>
      <div class="bus-popup-row">GPS updated ${ageSec}s ago</div>
    </div>`;
  }

  function recenterMap() {
    const stopObj = state.stops.find((s) => s.stop_id === state.stopId);
    const points = [[state.userLat, state.userLon]];
    if (stopObj) points.push([stopObj.lat, stopObj.lon]);
    if (state.destination) points.push([state.destination.lat, state.destination.lon]);
    if (points.length === 1) {
      map.setView(points[0], 14);
      return;
    }
    map.fitBounds(points, { padding: [60, 60], maxZoom: 15 });
  }

  // ------------------------------------------------------------------------
  // Interactive Actions (Mode, GPS, Active Route Jump)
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
    drawUserMarkerAndWalkLine();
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
    state.hasFitBoundsForRoute = null;
    $("select-route").value = active.route_id;
    await selectRoute(active.route_id, null);
  }

  function startAutoRefresh() {
    if (state.autoPollTimer) clearInterval(state.autoPollTimer);
    state.autoPollTimer = setInterval(() => {
      if (!state.demoMode) {
        refreshEta();
      }
    }, 15000);
  }

  // Click-away closes destination results
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".dest-search-wrap")) hideDestResults();
  });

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
