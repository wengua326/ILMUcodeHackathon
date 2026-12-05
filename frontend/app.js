/* ==========================================================================
   JomBas — Frontend Commute Controller & Interactive Leaflet Map
   Sprint 4: map-first single-column UI, unified route selector popover,
   time-picker departures, manual boarding-stop lock, rescue modal.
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
    departTime: null, // set to current MYT HH:MM on load
    manualBoardingStopId: null, // set when the user clicks a stop dot
    activePresetId: null,
    // Missed-Bus Rescue state
    altModalOpen: false,
    lastAltResponse: null,
    // Ride watch (bell) state
    rideWatchActive: false,
    bellTriggered: false,
    gpsWatchId: null,
    wakeLock: null,
    rideTarget: null, // {lat, lon, name} of alighting stop
    // Safe Ride state
    safeModalOpen: false,
    activeSafeToken: null,
    activeShareUrl: null,
    fakeCallTimer: null,
    fakeCallActive: false,
    fcRingOsc: null,
    // Impact state
    impactModalOpen: false,
    impactRange: "day",
    // Scheduler state
    scheduledLegs: [],
    alerted15: new Set(),
    alerted3: new Set(),
    routes: [],
    stops: [],
    lastEtaResponse: null,
    lastPlanResponse: null,
    autoPollTimer: null,
    replayTimer: null,
    destSearchTimer: null,
    routePopoverOpen: false,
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
    // Depart-time defaults to the current MYT HH:MM
    const now = new Date();
    const mytNow = new Date(now.getTime() + (8 * 60 + now.getTimezoneOffset()) * 60000);
    state.departTime = `${String(mytNow.getHours()).padStart(2, "0")}:${String(mytNow.getMinutes()).padStart(2, "0")}`;
    $("depart-time-input").value = state.departTime;

    await loadRoutes();
    await selectRoute(state.routeId, state.stopId);
    loadSchedule();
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

    // Route selector popover
    $("btn-route-picker").addEventListener("click", (e) => {
      e.stopPropagation();
      toggleRoutePopover(!state.routePopoverOpen);
    });
    $("route-search").addEventListener("input", renderRouteList);
    $("route-search").addEventListener("click", (e) => e.stopPropagation());
    $("chk-live-only").addEventListener("change", renderRouteList);
    document.addEventListener("click", (e) => {
      if (state.routePopoverOpen && !e.target.closest(".route-picker-wrap")) {
        toggleRoutePopover(false);
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (state.routePopoverOpen) toggleRoutePopover(false);
        if (state.altModalOpen) setAltModal(false);
        if (state.safeModalOpen) setSafeModal(false);
        if (state.impactModalOpen) setImpactModal(false);
        if (state.fakeCallActive) endFakeCall();
        hideDestResults();
      }
    });

    // Destination search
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

    // Depart time: single time picker — changes immediately re-plan
    $("depart-time-input").addEventListener("change", (e) => {
      if (e.target.value) {
        state.departTime = e.target.value;
        refreshEta();
      }
    });

    // Missed-bus rescue modal
    $("btn-missed-bus").addEventListener("click", () => setAltModal(!state.altModalOpen));
    $("btn-close-alt").addEventListener("click", () => setAltModal(false));
    $("alt-backdrop").addEventListener("click", () => setAltModal(false));

    // Ring the Bus Bell (ride watch)
    $("btn-ride-watch").addEventListener("click", toggleRideWatch);
    $("btn-test-bell").addEventListener("click", () => triggerBell(true));
    $("btn-got-off").addEventListener("click", () => {
      dismissBell();
      promptLogImpactTrip();
    });
    $("btn-stop-watch").addEventListener("click", () => stopRideWatch(true));

    // Safe Ride modal
    $("btn-safe-ride").addEventListener("click", () => setSafeModal(!state.safeModalOpen));
    $("btn-close-safe").addEventListener("click", () => setSafeModal(false));
    $("safe-backdrop").addEventListener("click", () => setSafeModal(false));
    $("btn-start-share").addEventListener("click", startShareRide);
    $("btn-copy-link").addEventListener("click", copyShareLink);
    $("btn-arrived-safe").addEventListener("click", arrivedSafely);
    $("btn-silent-sos").addEventListener("click", silentSOS);
    $("btn-copy-sos").addEventListener("click", copySOSMessage);
    $("btn-fake-call").addEventListener("click", startFakeCall);
    $("btn-fc-answer").addEventListener("click", answerFakeCall);
    $("btn-fc-decline").addEventListener("click", endFakeCall);
    $("btn-fc-end").addEventListener("click", endFakeCall);

    // Impact modal
    $("btn-impact").addEventListener("click", () => setImpactModal(!state.impactModalOpen));
    $("btn-close-impact").addEventListener("click", () => setImpactModal(false));
    $("impact-backdrop").addEventListener("click", () => setImpactModal(false));

    // AI scheduler ask bar
    $("btn-ask-plan").addEventListener("click", submitAskPrompt);
    $("ask-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") submitAskPrompt();
    });
    document.querySelectorAll(".impact-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.impactRange = tab.dataset.range;
        document.querySelectorAll(".impact-tab").forEach((t) =>
          t.classList.toggle("is-active", t === tab)
        );
        loadImpact();
      });
    });
    $("btn-log-trip").addEventListener("click", logCurrentTrip);
    $("btn-copy-report").addEventListener("click", copyImpactReport);

    // Load saved trusted contact from localStorage (never sent to backend)
    const savedName = localStorage.getItem("jombas_contact_name");
    const savedPhone = localStorage.getItem("jombas_contact_phone");
    if (savedName) $("safe-contact-name").value = savedName;
    if (savedPhone) $("safe-contact-phone").value = savedPhone;
    ["safe-contact-name", "safe-contact-phone"].forEach((id) => {
      $(id).addEventListener("input", () => {
        localStorage.setItem(
          "jombas_contact_name",
          $("safe-contact-name").value.trim() || "Roommate"
        );
        localStorage.setItem("jombas_contact_phone", $("safe-contact-phone").value.trim());
      });
    });

    // Reset boarding stop to auto
    $("btn-reset-stop").addEventListener("click", () => {
      state.manualBoardingStopId = null;
      $("btn-reset-stop").classList.add("is-hidden");
      refreshEta();
    });

    // Map toolbar
    $("btn-gps-locate").addEventListener("click", requestUserGPS);
    $("btn-recenter").addEventListener("click", recenterMap);
    $("btn-jump-live").addEventListener("click", jumpToActiveLiveRoute);

    // Replay controls
    $("btn-replay-play").addEventListener("click", () => {
      state.replayPlaying = !state.replayPlaying;
      $("btn-replay-play").textContent = state.replayPlaying ? "⏸ Pause" : "▶ Play";
    });
    $("replay-scrubber").addEventListener("input", (e) => {
      state.replayTick = Number(e.target.value);
      updateReplayTickLabel();
      refreshEta();
    });
  }

  // ------------------------------------------------------------------------
  // Route selector popover (unified ~230 Rapid KL + MRT Feeder routes)
  // ------------------------------------------------------------------------
  function toggleRoutePopover(open) {
    state.routePopoverOpen = open;
    $("route-popover").classList.toggle("is-hidden", !open);
    $("btn-route-picker").setAttribute("aria-expanded", String(open));
    if (open) {
      renderRouteList();
      $("route-search").focus();
    }
  }

  async function loadRoutes() {
    try {
      const res = await fetch("/api/routes");
      const data = await res.json();
      state.routes = data.routes || [];
      updateRoutePickerLabel();
    } catch (err) {
      console.error("Failed to load routes", err);
    }
  }

  function updateRoutePickerLabel() {
    const r = state.routes.find((x) => x.route_id === state.routeId);
    $("route-picker-label").textContent = r ? r.route_short_name : state.routeId;
  }

  function renderRouteList() {
    const q = ($("route-search").value || "").trim().toLowerCase();
    const liveOnly = $("chk-live-only").checked;
    const list = $("route-list");
    const filtered = state.routes.filter((r) => {
      if (liveOnly && r.live_bus_count === 0) return false;
      if (!q) return true;
      return `${r.route_id} ${r.route_short_name} ${r.route_long_name}`.toLowerCase().includes(q);
    });

    list.innerHTML = "";
    if (!filtered.length) {
      list.innerHTML = '<div class="route-list-empty">No matching routes</div>';
      return;
    }

    filtered.slice(0, 80).forEach((r) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = `route-list-item ${r.route_id === state.routeId ? "is-selected" : ""}`;
      item.setAttribute("role", "option");
      const liveTag = r.live_bus_count > 0 ? `<span class="route-live-count has-live">${r.live_bus_count} live</span>` : "";
      item.innerHTML = `
        <span class="route-item-code">${escapeHtml(r.route_short_name)}</span>
        <span class="route-item-name">${escapeHtml(r.route_long_name)}</span>
        ${liveTag}
      `;
      item.addEventListener("click", async () => {
        if (r.route_id === state.routeId) {
          toggleRoutePopover(false);
          return;
        }
        toggleRoutePopover(false);
        state.manualBoardingStopId = null;
        $("btn-reset-stop").classList.add("is-hidden");
        state.routeId = r.route_id;
        updateRoutePickerLabel();
        await selectRoute(r.route_id, null);
      });
      list.appendChild(item);
    });
  }

  // ------------------------------------------------------------------------
  // Route & stop data
  // ------------------------------------------------------------------------
  async function selectRoute(routeId, preferredStopId) {
    state.routeId = routeId;
    updateRoutePickerLabel();

    try {
      const [stopsRes, shapeRes] = await Promise.all([
        fetch(`/api/routes/${encodeURIComponent(routeId)}/stops`),
        fetch(`/api/routes/${encodeURIComponent(routeId)}/shape`),
      ]);
      const stopsData = await stopsRes.json();
      const shapeData = await shapeRes.json();

      state.stops = stopsData.stops || [];
      if (!state.manualBoardingStopId) {
        renderStopAuto(stopsData.stops || [], preferredStopId);
      }
      drawRouteGeometry(shapeData.shapes || []);
      highlightTargetStop();
      await refreshEta();
    } catch (err) {
      console.error("Error selecting route", err);
      renderErrorState("Unable to load route geometry from Rapid KL GTFS.");
    }
  }

  function renderStopAuto(stops, preferredStopId) {
    if (!stops.length) return;
    let chosen = preferredStopId;
    if (!chosen || !stops.some((s) => s.stop_id === chosen)) {
      chosen = stops[Math.min(stops.length - 1, Math.floor(stops.length * 0.45))].stop_id;
    }
    state.stopId = chosen;
  }

  // ------------------------------------------------------------------------
  // Data refresh
  // ------------------------------------------------------------------------
  async function refreshEta() {
    if (!state.routeId || !state.stopId) return;
    try {
      const planRes = await fetchPlan();
      if (planRes && planRes.boarding_stop) {
        if (state.manualBoardingStopId && planRes.boarding_stop.stop_id !== state.manualBoardingStopId) {
          // manual lock didn't resolve on this shape — fall back silently
          state.manualBoardingStopId = null;
          $("btn-reset-stop").classList.add("is-hidden");
        }
        state.stopId = planRes.boarding_stop.stop_id;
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
      updateReplayRideWatch(data);
      if (planRes) {
        state.lastPlanResponse = planRes;
        renderPlan(planRes);
      } else {
        state.lastPlanResponse = null;
        $("plan-itinerary").innerHTML = "";
        $("plan-nudge").classList.add("is-hidden");
      }
      // Subtle amber highlight on Missed-the-bus (never auto-open a modal)
      const shouldHighlight =
        data.decision?.state === "too_late" ||
        (planRes?.match?.stop_wait_min ?? 0) > 20 ||
        (data.upcoming_buses || []).length === 0;
      $("btn-missed-bus").classList.toggle("is-attention", shouldHighlight);

      // Night highlight for Safe Ride (after 19:00 or before 06:00 MYT)
      const nowMyt = new Date(Date.now() + 8 * 3600 * 1000 + new Date().getTimezoneOffset() * 60000);
      const night = nowMyt.getHours() >= 19 || nowMyt.getHours() < 6;
      $("btn-safe-ride").classList.toggle("is-night", night);

      if (state.altModalOpen) refreshAlternatives();
    } catch (err) {
      if (err && err.message && /HTTP \d+/.test(err.message)) {
        console.error(`ETA HTTP error: ${err.message} for route ${state.routeId}`);
      } else if (err instanceof TypeError) {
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
      depart_time: state.departTime || "now",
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
    if (state.manualBoardingStopId) {
      params.set("boarding_stop_id", state.manualBoardingStopId);
    }
    return fetch(`/api/plan?${params.toString()}`)
      .then((res) => (res.ok ? res.json() : null))
      .catch(() => null);
  }

  // ------------------------------------------------------------------------
  // Destination search (route stops + landmarks + Nominatim geocode)
  // ------------------------------------------------------------------------
  async function searchDestinations(q) {
    const qLower = q.toLowerCase();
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

    const landmarks = [
      { name: "MRT Phileo Damansara", lat: 3.129, lon: 101.6435 },
      { name: "Fakulti Sains Komputer UM", lat: 3.1282, lon: 101.6512 },
      { name: "Perpustakaan UM", lat: 3.1273, lon: 101.6536 },
      { name: "Pusat Sukan UM", lat: 3.1247, lon: 101.6519 },
      { name: "Kolej Kediaman 1 / 4 / 5 / 10 UM", lat: 3.1252, lon: 101.6566 },
      { name: "Eastin Hotel", lat: 3.1283, lon: 101.6429 },
      { name: "MAHSA University", lat: 3.1197, lon: 101.6428 },
      { name: "Tiara Damansara", lat: 3.1268, lon: 101.6378 },
    ];
    const landmarkMatches = landmarks
      .filter((l) => l.name.toLowerCase().includes(qLower))
      .slice(0, 2)
      .map((l) => ({ type: "place", name: l.name, sub: "Popular landmark", lat: l.lat, lon: l.lon }));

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
    // Guard against a stale async render: if the input changed while the
    // geocode fetch was in flight, drop these results (a newer render wins).
    const currentQ = ($("dest-search").value || "").trim();
    if (currentQ !== q) {
      return;
    }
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
    // New destination = new ride: reset any bell state
    state.bellTriggered = false;
    dismissBell();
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
    $("plan-itinerary").innerHTML = "";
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
  // Rendering
  // ------------------------------------------------------------------------
  function renderEtaResponse(data) {
    const dec = data.decision;
    $("buses-count-label").textContent = `${(data.upcoming_buses || []).length} approaching`;

    // Feed freshness in the map footer
    $("user-coord-hint").textContent =
      (data.mode === "replay" ? "REPLAY MODE · " : "") +
      `LIVE · ${data.generated_at_myt} · Tip: Click the map to set your starting point.`;

    const anyLiveRoute = state.routes.find((r) => r.live_bus_count > 0 && r.route_id !== state.routeId);
    $("btn-jump-live").classList.toggle(
      "is-hidden",
      !(data.mode === "live" && (data.upcoming_buses || []).length === 0 && Boolean(anyLiveRoute))
    );

    renderBusList(data);
  }

  function renderPlan(plan) {
    const match = plan.match || {};

    // Time Leave readout
    const leaveValue = $("leave-time-value");
    const leaveBadge = $("leave-time-badge");
    if (match.optimal_leave_myt) {
      leaveValue.textContent = match.optimal_leave_myt;
    } else if (match.bus_arrival_myt) {
      leaveValue.textContent = match.bus_arrival_myt;
    } else {
      leaveValue.textContent = "—";
    }
    const matchType = match.match_type || "";
    if (matchType === "Live GPS") {
      leaveBadge.textContent = "Live GPS";
      leaveBadge.className = "tag tag-live";
      leaveBadge.classList.remove("is-hidden");
    } else if (matchType.includes("Replay")) {
      leaveBadge.textContent = "Replay";
      leaveBadge.className = "tag tag-replay";
      leaveBadge.classList.remove("is-hidden");
    } else if (matchType.includes("Scheduled")) {
      leaveBadge.textContent = "Scheduled";
      leaveBadge.className = "tag tag-scheduled";
      leaveBadge.classList.remove("is-hidden");
    } else {
      leaveBadge.classList.add("is-hidden");
    }

    // Boarding stop readout + reset link only when manually locked
    $("boarding-stop-value").textContent = plan.boarding_stop
      ? plan.boarding_stop.stop_name
      : "Detecting…";
    $("btn-reset-stop").classList.toggle("is-hidden", !state.manualBoardingStopId);

    // Compact itinerary rows
    const itineraryBox = $("plan-itinerary");
    itineraryBox.innerHTML = "";
    const rows = [];
    for (const step of plan.itinerary || []) {
      if (step.step === "arrive") continue; // arrival shown inline below
      const icon = step.step === "walk" || step.step === "walk_final" ? "🚶" : "🚌";
      rows.push({ icon, label: step.label });
    }
    if (match.bus_arrival_myt) {
      rows.push({
        icon: "⏱",
        label: `Bus ${match.license_plate || "scheduled"} at ${match.bus_arrival_myt}`,
        extra: match.stop_wait_min != null ? `wait ~${match.stop_wait_min} min` : null,
      });
    }
    if (plan.arrival_myt) {
      rows.push({ icon: "🏁", label: `Arrive ~${plan.arrival_myt}`, strong: true });
    }
    rows.forEach((r) => {
      const row = document.createElement("div");
      row.className = `plan-step ${r.strong ? "is-strong" : ""}`;
      row.innerHTML = `
        <span class="plan-step-icon" aria-hidden="true">${r.icon}</span>
        <span class="plan-step-label">${escapeHtml(r.label)}</span>
        ${r.extra ? `<span class="plan-step-wait">${escapeHtml(r.extra)}</span>` : ""}
      `;
      itineraryBox.appendChild(row);
    });

    // Smart wait-cutting nudge
    const nudgeEl = $("plan-nudge");
    if (match.nudge) {
      nudgeEl.textContent = `💡 ${match.nudge}`;
      nudgeEl.classList.remove("is-hidden");
    } else {
      nudgeEl.classList.add("is-hidden");
    }

    // Boarding stop marker + walk polylines
    if (plan.boarding_stop) {
      highlightTargetStopFromPlan(plan);
    }
    drawWalkGeometryFromPlan(plan);

    // Ring-the-bell button visibility + last-bus banners
    renderRideWatchButton();
    const routeShort =
      state.routes.find((r) => r.route_id === plan.route_id)?.route_short_name || "Bus";
    renderLastBusBanners(plan, routeShort);
  }

  function renderBusList(data) {
    const list = $("bus-list");
    const buses = data.upcoming_buses || [];

    if (!buses.length) {
      const anyLiveRoute = state.routes.find((r) => r.live_bus_count > 0);
      list.innerHTML = `
        <div class="empty-state">
          <p>
            No live Route <strong>${escapeHtml(data.route.route_short_name)}</strong> buses approaching right now.
            ${data.excluded_buses_count > 0 ? `(${data.excluded_buses_count} on route already passed or opposite direction.)` : ""}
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
      if (b.possible_traffic_delay) tags.push('<span class="tag tag-slow">Slow Traffic</span>');
      if (b.is_stale) tags.push('<span class="tag tag-stale">Stale >3m</span>');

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
    $("leave-time-value").textContent = "—";
    const itineraryBox = $("plan-itinerary");
    itineraryBox.innerHTML = `<div class="plan-step"><span class="plan-step-label">${escapeHtml(message)}</span></div>`;
  }

  // ------------------------------------------------------------------------
  // Map geometry & markers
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
        // Manual boarding-stop lock
        state.manualBoardingStopId = s.stop_id;
        $("btn-reset-stop").classList.remove("is-hidden");
        $("boarding-stop-value").textContent = s.stop_name;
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
    placeTargetStopMarker(stopObj.lat, stopObj.lon, stopObj.stop_name);
    drawUserMarker();
  }

  function highlightTargetStopFromPlan(plan) {
    const bs = plan.boarding_stop;
    placeTargetStopMarker(bs.lat, bs.lon, bs.stop_name);
  }

  function placeTargetStopMarker(lat, lon, name) {
    if (targetStopMarker) map.removeLayer(targetStopMarker);
    targetStopMarker = L.marker([lat, lon], {
      icon: L.divIcon({
        className: "",
        html: '<div class="target-stop-badge"></div>',
        iconSize: [16, 16],
        iconAnchor: [8, 8],
      }),
      zIndexOffset: 500,
    })
      .bindPopup(`<strong>Boarding Stop</strong><br/>${escapeHtml(name)}`)
      .addTo(map);
  }

  function drawUserMarker() {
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
  }

  function drawWalkGeometryFromPlan(plan) {
    walkLineLayer.clearLayers();
    walkFromAlightLayer.clearLayers();

    const walk = plan.walk_to_board;
    if (walk && walk.walk_geometry && walk.walk_geometry.length >= 2) {
      L.polyline(walk.walk_geometry, {
        color: "#ea580c",
        weight: 3.5,
        dashArray: "5 7",
        opacity: 0.9,
      }).addTo(walkLineLayer);
    }

    const walkAlight = plan.walk_from_alight;
    if (walkAlight && walkAlight.walk_geometry && walkAlight.walk_geometry.length >= 2) {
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
  // Missed-Bus Rescue Modal
  // ------------------------------------------------------------------------
  function setAltModal(open) {
    state.altModalOpen = open;
    $("alternatives-modal").classList.toggle("is-hidden", !open);
    $("alt-backdrop").classList.toggle("is-hidden", !open);
    $("btn-missed-bus").classList.toggle("is-on", open);
    if (open) refreshAlternatives();
  }

  async function refreshAlternatives() {
    const params = new URLSearchParams({
      route_id: state.routeId,
      user_lat: String(state.userLat),
      user_lon: String(state.userLon),
      depart_time: state.departTime || "now",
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
    if (state.manualBoardingStopId) {
      params.set("boarding_stop_id", state.manualBoardingStopId);
    }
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

  function renderAlternatives(data) {
    const cardsBox = $("alt-cards");
    const destNote = $("alt-dest-note");
    cardsBox.innerHTML = "";

    const nextBus = data.next_bus || {};
    const umBus = data.um_bus || {};
    const grab = data.grab || {};
    const hasDest = data.has_destination;
    const routeShort = data.route_id
      ? (state.routes.find((r) => r.route_id === data.route_id)?.route_short_name || "Bus")
      : "Bus";

    const options = [];
    if (nextBus.available) options.push({ key: "bus", ts: nextBus.eta_destination_ts, cost: nextBus.cost_rm });
    if (umBus.available) options.push({ key: "um", ts: umBus.eta_destination_ts, cost: umBus.cost_rm });
    if (grab.available) options.push({ key: "grab", ts: grab.eta_destination_ts, cost: grab.cost_rm });
    const fastestKey = options.length > 1 ? options.reduce((a, b) => (a.ts <= b.ts ? a : b)).key : null;
    const cheapestKey = options.length > 1 ? options.reduce((a, b) => (a.cost <= b.cost ? a : b)).key : null;

    // Card 1 — dynamic route name
    cardsBox.appendChild(
      buildAltCard({
        icon: "🚌",
        title: `Next Bus (${routeShort})`,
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

    cardsBox.appendChild(
      buildAltCard({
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

    cardsBox.appendChild(
      buildAltCard({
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
        <span class="alt-title">${escapeHtml(opts.title)}</span>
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

  // ------------------------------------------------------------------------
  // "Ring the Bus Bell" — near-destination alight alert
  // ------------------------------------------------------------------------
  function toggleRideWatch() {
    if (state.rideWatchActive) {
      stopRideWatch(true);
      return;
    }
    const alight = state.lastPlanResponse?.alighting_stop;
    if (!alight) return;
    state.rideWatchActive = true;
    state.rideTarget = { lat: alight.lat, lon: alight.lon, name: alight.stop_name };

    // Politely ask for notification permission on first activation
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }

    // Keep the screen awake during the ride (unsupported browsers pass silently)
    try {
      navigator.wakeLock?.request("screen").then((lock) => {
        state.wakeLock = lock;
      }).catch(() => {});
    } catch (_) {}

    // Real GPS watch (works even off the bus route)
    if (navigator.geolocation) {
      state.gpsWatchId = navigator.geolocation.watchPosition(
        (pos) => {
          const d = distanceMeters(
            pos.coords.latitude, pos.coords.longitude,
            state.rideTarget.lat, state.rideTarget.lon
          );
          updateRideWatchBar(d);
          if (d <= 400) triggerBell(false, d);
        },
        () => {},
        { enableHighAccuracy: true }
      );
    }
    updateRideWatchBar(null);
    renderRideWatchButton();
  }

  function stopRideWatch(clearBell) {
    state.rideWatchActive = false;
    state.rideTarget = null;
    if (state.gpsWatchId !== null && navigator.geolocation) {
      navigator.geolocation.clearWatch(state.gpsWatchId);
      state.gpsWatchId = null;
    }
    try {
      state.wakeLock?.release();
    } catch (_) {}
    state.wakeLock = null;
    $("ride-watch-bar").classList.add("is-hidden");
    if (clearBell) dismissBell();
    renderRideWatchButton();
  }

  function renderRideWatchButton() {
    const btn = $("btn-ride-watch");
    const alight = state.lastPlanResponse?.alighting_stop;
    if (!alight) {
      btn.classList.add("is-hidden");
      return;
    }
    btn.classList.remove("is-hidden");
    if (state.rideWatchActive) {
      btn.textContent = `🟢 Watching stop (${alight.stop_name.split(" ").slice(0, 3).join(" ")})`;
      btn.classList.add("is-watching");
    } else {
      btn.textContent = "🔔 On the bus";
      btn.classList.remove("is-watching");
    }
  }

  function updateRideWatchBar(distM) {
    if (!state.rideWatchActive || !state.rideTarget) return;
    $("ride-watch-bar").classList.remove("is-hidden");
    const dLabel = distM != null ? `${(distM / 1000).toFixed(1)} km` : "…";
    $("ride-watch-text").textContent = `${dLabel} to ${state.rideTarget.name}`;
  }

  // Replay-mode: watch the active replay bus's distance to the alighting stop
  function updateReplayRideWatch(etaData) {
    if (!state.rideWatchActive || !state.rideTarget || !state.demoMode) return;
    const bus = (etaData.upcoming_buses || [])[0];
    if (!bus) return;
    const vehicles = (etaData.all_route_vehicles || []).find(
      (v) => v.vehicle_id === bus.vehicle_id
    );
    if (!vehicles) return;
    const d = distanceMeters(
      vehicles.lat, vehicles.lon, state.rideTarget.lat, state.rideTarget.lon
    );
    updateRideWatchBar(d);
    if (d <= 400) triggerBell(false, d);
  }

  function triggerBell(isTest, distM) {
    if (state.bellTriggered && !isTest) return; // once per ride
    if (!isTest) state.bellTriggered = true;
    const name = state.rideTarget?.name || "your stop";
    const dLabel = distM != null ? `~${Math.round(distM)} m away` : "approaching";

    // On-screen banner
    $("bell-banner-sub").textContent = `Approaching ${name} (${dLabel})`;
    $("bell-banner").classList.remove("is-hidden");

    // Vibration
    try {
      navigator.vibrate?.([250, 120, 250, 120, 400]);
    } catch (_) {}

    // Two-tone transit chime via Web Audio (880 -> 660 Hz, ~0.4s)
    playBellChime();

    // Browser notification
    if ("Notification" in window && Notification.permission === "granted") {
      try {
        new Notification("JomBas · Ring the bus bell!", {
          body: `Next stop is yours: ${name} (${dLabel})`,
        });
      } catch (_) {}
    }
  }

  function playBellChime() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const tone = (freq, start, dur) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.frequency.value = freq;
        osc.type = "sine";
        gain.gain.setValueAtTime(0.001, ctx.currentTime + start);
        gain.gain.exponentialRampToValueAtTime(0.4, ctx.currentTime + start + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + start + dur);
        osc.connect(gain).connect(ctx.destination);
        osc.start(ctx.currentTime + start);
        osc.stop(ctx.currentTime + start + dur + 0.05);
      };
      tone(880, 0, 0.2); // first tone
      tone(660, 0.2, 0.2); // second tone
    } catch (_) {}
  }

  function dismissBell() {
    $("bell-banner").classList.add("is-hidden");
    if (state.rideWatchActive) stopRideWatch(false);
    state.bellTriggered = false;
  }

  // ------------------------------------------------------------------------
  // Last-Bus banners (night relevance only — zero daytime clutter)
  // ------------------------------------------------------------------------
  function renderLastBusBanners(plan, routeShortName) {
    const lb = plan.last_bus;
    const banner = $("lastbus-banner");
    const returnBanner = $("return-lastbus-banner");

    if (lb && lb.missed_last_bus) {
      banner.innerHTML = `
        <span>🌙 Last ${escapeHtml(routeShortName)} bus (~${lb.last_bus_time_myt}) has ended for tonight</span>
        <button id="btn-lastbus-grab" class="lastbus-action" type="button">Check Grab / Alternatives</button>
      `;
      banner.classList.remove("is-hidden");
      const grabBtn = $("btn-lastbus-grab");
      if (grabBtn) grabBtn.addEventListener("click", () => setAltModal(true));
    } else if (lb && lb.warn_outbound) {
      banner.innerHTML = `
        <span>🌙 Last ${escapeHtml(routeShortName)} bus tonight: ~${lb.last_bus_time_myt} MYT ·
        leave by ${lb.leave_by_myt} (Scheduled)</span>
      `;
      banner.classList.remove("is-hidden");
    } else {
      banner.classList.add("is-hidden");
    }

    const rb = plan.return_last_bus;
    if (rb && rb.available) {
      returnBanner.innerHTML = `
        <span>🏠 Last ${escapeHtml(routeShortName)} bus back: ~${rb.last_bus_time_myt} from
        ${escapeHtml(rb.boarding_stop_name)} (Scheduled)</span>
      `;
      returnBanner.classList.remove("is-hidden");
    } else {
      returnBanner.classList.add("is-hidden");
    }
  }

  // ------------------------------------------------------------------------
  // Safe Ride — night safety suite (opt-in, zero PII to backend)
  // ------------------------------------------------------------------------
  function setSafeModal(open) {
    state.safeModalOpen = open;
    $("safe-ride-modal").classList.toggle("is-hidden", !open);
    $("safe-backdrop").classList.toggle("is-hidden", !open);
    $("btn-safe-ride").classList.toggle("is-on", open);
    if (open) updateEmergencyReadout();
  }

  function currentPlanFacts() {
    const plan = state.lastPlanResponse;
    const route =
      state.routes.find((r) => r.route_id === state.routeId)?.route_short_name || state.routeId;
    const bus = (state.lastEtaResponse?.upcoming_buses || []).find((b) => !b.is_stale);
    return {
      routeShort: route,
      plate: bus?.license_plate || null,
      boarding: plan?.boarding_stop?.stop_name || state.stops.find((s) => s.stop_id === state.stopId)?.stop_name || "—",
      alighting: plan?.alighting_stop?.stop_name || null,
      etaArrivalMyt: plan?.arrival_myt || plan?.match?.bus_arrival_myt || null,
      etaArrivalTs: plan?.arrival_ts || plan?.match?.bus_arrival_ts || null,
    };
  }

  function updateEmergencyReadout() {
    const facts = currentPlanFacts();
    $("er-route-val").textContent = facts.plate
      ? `Rapid KL ${facts.routeShort} · Plate ${facts.plate}`
      : `Rapid KL ${facts.routeShort} · No live plate detected`;
    // Nearest stop to the user's pin (live GPS falls back to the map pin)
    let nearest = null;
    let bestD = Infinity;
    for (const s of state.stops) {
      const d = distanceMeters(state.userLat, state.userLon, s.lat, s.lon);
      if (d < bestD) {
        bestD = d;
        nearest = s;
      }
    }
    $("er-loc-val").textContent = nearest
      ? `Near ${nearest.stop_name} (${state.userLat.toFixed(4)}, ${state.userLon.toFixed(4)})`
      : `${state.userLat.toFixed(4)}, ${state.userLon.toFixed(4)}`;
    // Optional 4th dial button for the saved contact
    const phone = ($("safe-contact-phone").value || "").replace(/\D/g, "");
    const name = ($("safe-contact-name").value || "").trim() || "Roommate";
    const dial = $("dial-contact");
    if (phone.length >= 9) {
      dial.classList.remove("is-hidden");
      dial.href = `tel:${phone}`;
      dial.textContent = `📞 Call ${name}`;
    } else {
      dial.classList.add("is-hidden");
    }
  }

  function normalizeWaPhone(raw) {
    const digits = (raw || "").replace(/\D/g, "");
    if (!digits) return "";
    if (digits.startsWith("60")) return digits;
    if (digits.startsWith("0")) return `60${digits.slice(1)}`;
    return `60${digits}`;
  }

  async function startShareRide() {
    const facts = currentPlanFacts();
    if (!facts.alighting || !facts.etaArrivalTs) {
      alert("Set a destination first so the ride can be shared.");
      return;
    }
    try {
      const res = await fetch("/api/safe-rides", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          route_short_name: facts.routeShort,
          license_plate: facts.plate,
          boarding_stop: facts.boarding,
          alighting_stop: facts.alighting,
          eta_arrival_myt: facts.etaArrivalMyt || "",
          eta_arrival_ts: facts.etaArrivalTs,
          last_lat: state.userLat,
          last_lon: state.userLon,
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      state.activeSafeToken = data.token;
      state.activeShareUrl = `${window.location.origin}${data.share_url}`;
      $("share-active-row").classList.remove("is-hidden");
      $("btn-start-share").classList.add("is-hidden");

      // Open WhatsApp with the ride link if a contact is saved
      const phone = normalizeWaPhone($("safe-contact-phone").value);
      const msg = `I'm on Rapid KL ${facts.routeShort}${facts.plate ? ` (Plate ${facts.plate})` : ""} from ${facts.boarding} to ${facts.alighting}, arriving ~${facts.etaArrivalMyt}. Track me live: ${state.activeShareUrl}`;
      if (phone) {
        window.open(
          `https://wa.me/${phone}?text=${encodeURIComponent(msg)}`,
          "_blank",
          "noopener"
        );
      } else {
        copyToClipboard(msg);
      }
    } catch (err) {
      console.error("safe ride create error", err);
    }
  }

  function copyShareLink() {
    if (state.activeShareUrl) copyToClipboard(state.activeShareUrl);
  }

  async function arrivedSafely() {
    if (!state.activeSafeToken) return;
    try {
      await fetch(`/api/safe-rides/${state.activeSafeToken}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: "arrived_safe" }),
      });
    } catch (err) {
      console.error("safe ride patch error", err);
    }
    // reset the share UI
    state.activeSafeToken = null;
    state.activeShareUrl = null;
    $("share-active-row").classList.add("is-hidden");
    $("btn-start-share").classList.remove("is-hidden");
    // 1-tap trip logging
    promptLogImpactTrip();
  }

  async function getSOSLocation() {
    // Real GPS when available; never blocks — falls back to the map pin
    return new Promise((resolve) => {
      if (!navigator.geolocation) {
        resolve({ lat: state.userLat, lon: state.userLon });
        return;
      }
      navigator.geolocation.getCurrentPosition(
        (pos) => resolve({ lat: pos.coords.latitude, lon: pos.coords.longitude }),
        () => resolve({ lat: state.userLat, lon: state.userLon }),
        { enableHighAccuracy: true, timeout: 4000 }
      );
    });
  }

  async function buildSOSMessage() {
    const facts = currentPlanFacts();
    const loc = await getSOSLocation();
    const stop = facts.alighting || facts.boarding;
    return (
      `I feel unsafe on Rapid KL ${facts.routeShort}` +
      `${facts.plate ? ` (Plate: ${facts.plate})` : ""} — ` +
      `my live pin: https://maps.google.com/?q=${loc.lat},${loc.lon}. ` +
      `Please call me / meet me at ${stop}.`
    );
  }

  async function silentSOS() {
    const msg = await buildSOSMessage();
    const phone = normalizeWaPhone($("safe-contact-phone").value);
    if (phone) {
      window.open(
        `https://wa.me/${phone}?text=${encodeURIComponent(msg)}`,
        "_blank",
        "noopener"
      );
    } else {
      copyToClipboard(msg);
    }
  }

  async function copySOSMessage() {
    copyToClipboard(await buildSOSMessage());
  }

  // ------------------------------------------------------------------------
  // Fake call — discreet escape
  // ------------------------------------------------------------------------
  function startFakeCall() {
    state.fakeCallActive = true;
    const overlay = $("fake-call-overlay");
    overlay.classList.remove("is-hidden");
    $("fc-countdown").classList.remove("is-hidden");
    $("fc-countdown").textContent = "Incoming call in 5s…";
    $("fc-incoming").classList.add("is-hidden");
    $("fc-active").classList.add("is-hidden");

    let remaining = 5;
    clearInterval(state.fakeCallTimer);
    state.fakeCallTimer = setInterval(() => {
      remaining -= 1;
      if (remaining <= 0) {
        clearInterval(state.fakeCallTimer);
        showIncomingCall();
      } else {
        $("fc-countdown").textContent = `Incoming call in ${remaining}s… (tap to ring now)`;
      }
    }, 1000);
    // tap the countdown to ring immediately
    $("fc-countdown").onclick = () => {
      clearInterval(state.fakeCallTimer);
      showIncomingCall();
    };
  }

  function showIncomingCall() {
    const name = ($("safe-contact-name").value || "").trim() || "Roommate";
    $("fc-countdown").classList.add("is-hidden");
    $("fc-caller-name").textContent = name;
    $("fc-incoming").classList.remove("is-hidden");
    playRingtone();
    try {
      navigator.vibrate?.([500, 300, 500]);
    } catch (_) {}
  }

  function playRingtone() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      state.fcRingOsc = ctx;
      // classic double-ring pattern, repeating
      const ring = () => {
        if (!state.fakeCallActive) return;
        [0, 0.25].forEach((offset) => {
          const osc = ctx.createOscillator();
          const gain = ctx.createGain();
          osc.frequency.value = 440;
          osc.type = "sine";
          gain.gain.setValueAtTime(0.001, ctx.currentTime + offset);
          gain.gain.exponentialRampToValueAtTime(0.3, ctx.currentTime + offset + 0.03);
          gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + offset + 0.2);
          osc.connect(gain).connect(ctx.destination);
          osc.start(ctx.currentTime + offset);
          osc.stop(ctx.currentTime + offset + 0.25);
        });
      };
      ring();
      state.fakeCallTimer = setInterval(ring, 2000);
    } catch (_) {}
  }

  function answerFakeCall() {
    stopRingtone();
    $("fc-incoming").classList.add("is-hidden");
    $("fc-active").classList.remove("is-hidden");
    // live call timer
    let sec = 1;
    const facts = currentPlanFacts();
    $("fc-script").textContent = `Yeah I'm arriving at ${facts.alighting || "your stop"} in 2 minutes, see you there!`;
    clearInterval(state.fakeCallTimer);
    state.fakeCallTimer = setInterval(() => {
      sec += 1;
      const mm = String(Math.floor(sec / 60)).padStart(2, "0");
      const ss = String(sec % 60).padStart(2, "0");
      $("fc-timer").textContent = `${mm}:${ss}`;
    }, 1000);
  }

  function endFakeCall() {
    clearInterval(state.fakeCallTimer);
    stopRingtone();
    state.fakeCallActive = false;
    $("fake-call-overlay").classList.add("is-hidden");
    $("fc-countdown").classList.add("is-hidden");
    $("fc-incoming").classList.add("is-hidden");
    $("fc-active").classList.add("is-hidden");
  }

  function stopRingtone() {
    try {
      state.fcRingOsc?.close();
    } catch (_) {}
    state.fcRingOsc = null;
    clearInterval(state.fakeCallTimer);
  }

  // ------------------------------------------------------------------------
  // Impact report modal
  // ------------------------------------------------------------------------
  function setImpactModal(open) {
    state.impactModalOpen = open;
    $("impact-modal").classList.toggle("is-hidden", !open);
    $("impact-backdrop").classList.toggle("is-hidden", !open);
    if (open) loadImpact();
  }

  async function loadImpact() {
    try {
      const res = await fetch(`/api/impact?range=${state.impactRange}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      renderImpact(data);
    } catch (err) {
      console.error("impact fetch error", err);
    }
  }

  function renderImpact(data) {
    $("impact-wait").textContent = `${Math.round(data.total_wait_saved_min)} min`;
    $("impact-wait-sub").textContent = data.avg_wait_min != null
      ? `avg wait ${data.avg_wait_min} min`
      : "no waits logged yet";
    $("impact-money").textContent = `RM ${data.total_money_saved_rm.toFixed(2)}`;
    $("impact-co2").textContent = `${data.total_co2_saved_kg.toFixed(2)} kg`;
    $("impact-co2-sub").textContent = `≈ ${data.phone_charges_equiv} phone charges`;

    const tripsBox = $("impact-trips");
    if (!data.recent_trips.length) {
      tripsBox.innerHTML = '<div class="impact-empty">No trips in this range yet — log one below!</div>';
      return;
    }
    tripsBox.innerHTML = data.recent_trips
      .map((t) => {
        const when = new Date((t.created_at + 8 * 3600) * 1000).toISOString().slice(0, 16).replace("T", " ");
        const outcome = t.outcome === "caught" ? "✓" : "✕";
        const money = t.money_saved_rm != null ? ` · RM ${t.money_saved_rm.toFixed(2)} saved` : "";
        return `<div class="impact-trip-row">
          <span class="impact-trip-outcome is-${t.outcome}">${outcome}</span>
          <span class="impact-trip-route">${escapeHtml(t.route_short_name || t.route_id)}</span>
          <span class="impact-trip-detail">${escapeHtml(t.boarding_stop_name || "")} → ${escapeHtml(t.alighting_stop_name || "")}${money}</span>
          <span class="impact-trip-time mono-label">${when}</span>
        </div>`;
      })
      .join("");
  }

  async function logCurrentTrip() {
    const facts = currentPlanFacts();
    const plan = state.lastPlanResponse;
    const primaryBus = (state.lastEtaResponse?.upcoming_buses || []).find((b) => !b.is_stale);
    const my50 = $("chk-my50").checked;
    const waitMin = primaryBus ? Math.max(0, primaryBus.eta_mid_min - 2) : null;
    const payload = {
      user_id: "web-commuter",
      route_id: state.routeId,
      stop_id: state.stopId,
      trip_id: primaryBus?.trip_id || null,
      outcome: "caught",
      wait_min: waitMin,
      typical_headway_min: 20,
      route_short_name: facts.routeShort,
      boarding_stop_name: facts.boarding,
      alighting_stop_name: facts.alighting || facts.boarding,
      distance_km: null,
      grab_est_rm: null,
      bus_fare_rm: my50 ? 0.0 : 1.0,
    };
    // Enrich with distance & Grab estimate from the current alternatives data
    if (state.lastAltResponse) {
      const g = state.lastAltResponse.grab;
      if (g && g.available) {
        payload.grab_est_rm = g.price_low_rm;
        payload.distance_km = g.distance_km;
      }
    }
    if (payload.distance_km == null && plan?.alighting_stop) {
      const bs = plan.boarding_stop;
      const as = plan.alighting_stop;
      payload.distance_km = round1(
        distanceMeters(bs.lat, bs.lon, as.lat, as.lon) / 1000
      );
    }
    try {
      const res = await fetch("/api/checkins", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadImpact();
    } catch (err) {
      console.error("log trip error", err);
    }
  }

  function promptLogImpactTrip() {
    // 1-tap logging prompt after "I got off" / "I Arrived Safely"
    setImpactModal(true);
  }

  async function copyImpactReport() {
    try {
      const res = await fetch(`/api/impact?range=${state.impactRange}`);
      const d = await res.json();
      const report = [
        `# JomBas Commute Impact (${state.impactRange})`,
        ``,
        `- Trips logged: **${d.trips_count}** (caught ${d.caught_count})`,
        `- Wait time saved: **${Math.round(d.total_wait_saved_min)} min** (avg wait ${d.avg_wait_min ?? "—"} min)`,
        `- Money saved vs Grab: **RM ${d.total_money_saved_rm.toFixed(2)}**`,
        `- CO₂ saved: **${d.total_co2_saved_kg.toFixed(2)} kg** (≈ ${d.phone_charges_equiv} phone charges)`,
        `- Distance bussed: **${d.total_distance_km} km**`,
        ``,
        `_Data: official Rapid KL GTFS + OSRM walk routing. Formulas: wait saved = max(0, headway/2 − actual wait); money = max(0, Grab est − bus fare); CO₂ = km × 0.082._`,
      ].join("\n");
      copyToClipboard(report);
    } catch (err) {
      console.error("copy report error", err);
    }
  }

  function round1(x) {
    return Math.round(x * 10) / 10;
  }

  function copyToClipboard(text) {
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
    } else {
      fallbackCopy(text);
    }
  }

  function fallbackCopy(text) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
    } catch (_) {}
    document.body.removeChild(ta);
  }

  // ------------------------------------------------------------------------
  // AI scheduler — Ask JomBas natural-language planning + scheduled legs
  // ------------------------------------------------------------------------
  async function submitAskPrompt() {
    const prompt = $("ask-input").value.trim();
    if (prompt.length < 3) return;
    const btn = $("btn-ask-plan");
    btn.disabled = true;
    btn.textContent = "…";
    try {
      const res = await fetch("/api/schedule/parse-and-plan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          prompt,
          route_id: state.routeId,
          user_lat: state.userLat,
          user_lon: state.userLon,
          save: true,
          simulate_rain: state.simulateRain,
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      // Load Leg 1 onto the map + trip card right away
      const leg1 = (data.legs || []).find((l) => !l.error);
      if (leg1) {
        state.destination = {
          type: "place",
          name: leg1.destination.name,
          lat: leg1.destination.lat,
          lon: leg1.destination.lon,
          sourceInput: prompt,
        };
        $("dest-search").value = leg1.destination.name;
        $("btn-clear-dest").classList.remove("is-hidden");
        drawDestinationMarker();
        refreshEta();
      }
      await loadSchedule();
    } catch (err) {
      console.error("ask plan error", err);
    } finally {
      btn.disabled = false;
      btn.textContent = "Plan";
    }
  }

  async function loadSchedule() {
    try {
      const res = await fetch("/api/schedule?user_id=web-commuter");
      if (!res.ok) return;
      const data = await res.json();
      state.scheduledLegs = data.trips || [];
      renderSchedule();
      checkPreDepartureAlerts();
    } catch (err) {
      console.error("schedule fetch error", err);
    }
  }

  function renderSchedule() {
    const panel = $("schedule-panel");
    const box = $("schedule-legs");
    if (!state.scheduledLegs.length) {
      panel.classList.add("is-hidden");
      return;
    }
    panel.classList.remove("is-hidden");
    box.innerHTML = "";
    for (const t of state.scheduledLegs) {
      const card = document.createElement("div");
      card.className = "schedule-leg-card";
      const badge = t.match_type === "Live GPS" ? "tag-live" : "tag-scheduled";
      const gapLine = t.gap_warning
        ? `<div class="schedule-gap">⚠️ Miss ${t.bus_departure_myt} → next bus ${t.next_bus_myt} (+${t.gap_to_next_min} min wait)</div>`
        : "";
      const isReturn = /return/i.test(t.leg_label || "");
      card.innerHTML = `
        <div class="schedule-leg-head">
          <span class="route-item-code">${escapeHtml(t.route_short_name || t.route_id)}</span>
          <span class="schedule-leg-label">${escapeHtml(t.leg_label || "Leg")}${isReturn ? " · 🔁" : ""}</span>
          <span class="tag ${badge}">${escapeHtml(t.match_type || "Scheduled")}</span>
        </div>
        <div class="schedule-leg-route">${escapeHtml(t.origin_name || "Your location")} → ${escapeHtml(t.dest_name || "")}</div>
        <div class="schedule-leg-times">
          <span class="schedule-time-pill">Leave by <strong>${escapeHtml(t.recommended_leave_myt || "—")}</strong></span>
          <span class="schedule-time-pill">Board <strong>${escapeHtml(t.boarding_stop_name || "—")}</strong></span>
          <span class="schedule-time-pill">Bus <strong>${escapeHtml(t.bus_departure_myt || "—")}</strong></span>
        </div>
        ${gapLine}
        <div class="schedule-leg-actions">
          <button class="schedule-mini-btn" data-view="${t.id}" type="button">View on Map</button>
          <a class="schedule-mini-btn" href="/api/schedule/${t.id}/ics" download>📅 Calendar (.ics)</a>
          <button class="schedule-mini-btn" data-test="${t.id}" type="button">🔔 Test Alert</button>
          <button class="schedule-mini-btn is-del" data-del="${t.id}" type="button">×</button>
        </div>
      `;
      box.appendChild(card);
    }
    // wire actions
    box.querySelectorAll("[data-view]").forEach((b) =>
      b.addEventListener("click", () => viewScheduledLeg(Number(b.dataset.view)))
    );
    box.querySelectorAll("[data-test]").forEach((b) =>
      b.addEventListener("click", () => testScheduledAlert(Number(b.dataset.test)))
    );
    box.querySelectorAll("[data-del]").forEach((b) =>
      b.addEventListener("click", async () => {
        await fetch(`/api/schedule/${b.dataset.del}`, { method: "DELETE" });
        loadSchedule();
      })
    );
  }

  function viewScheduledLeg(tripId) {
    const t = state.scheduledLegs.find((x) => x.id === tripId);
    if (!t) return;
    // center the map on the leg's origin → destination
    if (t.origin_lat && t.dest_lat) {
      map.fitBounds(
        [
          [t.origin_lat, t.origin_lon],
          [t.dest_lat, t.dest_lon],
        ],
        { padding: [60, 60], maxZoom: 15 }
      );
    }
    // set the trip card destination to this leg
    state.destination = {
      type: "place",
      name: t.dest_name,
      lat: t.dest_lat,
      lon: t.dest_lon,
    };
    $("dest-search").value = t.dest_name || "";
    $("btn-clear-dest").classList.remove("is-hidden");
    drawDestinationMarker();
    // set depart time to the bus time
    if (t.bus_departure_myt) {
      state.departTime = t.bus_departure_myt;
      $("depart-time-input").value = t.bus_departure_myt;
    }
    refreshEta();
  }

  function testScheduledAlert(tripId) {
    const t = state.scheduledLegs.find((x) => x.id === tripId);
    if (!t) return;
    const gap = t.gap_to_next_min ? ` — next bus after is +${t.gap_to_next_min} min later!` : "!";
    fireSchedulerAlert(
      `⏰ Heads up: Leave at ${t.recommended_leave_myt} for ${t.route_short_name} to ${t.dest_name}${gap}`,
      true
    );
  }

  function checkPreDepartureAlerts() {
    const now = Math.floor(Date.now() / 1000);
    for (const t of state.scheduledLegs) {
      if (t.status !== "active" || !t.recommended_leave_ts) continue;
      const delta = t.recommended_leave_ts - now;
      if (delta <= 15 * 60 && delta > 3 * 60 && !state.alerted15.has(t.id)) {
        state.alerted15.add(t.id);
        const gap = t.gap_to_next_min ? ` — next bus after is +${t.gap_to_next_min} min later!` : "!";
        fireSchedulerAlert(
          `⏰ Heads up: Leave at ${t.recommended_leave_myt} for ${t.route_short_name} to ${t.dest_name}${gap}`,
          false
        );
      }
      if (delta <= 3 * 60 && delta > -60 && !state.alerted3.has(t.id)) {
        state.alerted3.add(t.id);
        fireSchedulerAlert(
          `🏃 Leave NOW for ${t.route_short_name} at ${t.boarding_stop_name}!`,
          false
        );
      }
    }
  }

  function fireSchedulerAlert(message, isTest) {
    // on-screen banner (reuses the bell banner styles via its own element)
    let banner = document.getElementById("scheduler-alert-banner");
    if (!banner) {
      banner = document.createElement("div");
      banner.id = "scheduler-alert-banner";
      banner.className = "bell-banner";
      const tripCard = document.querySelector(".trip-card");
      tripCard.prepend(banner);
    }
    banner.innerHTML = `
      <div class="bell-banner-main">${escapeHtml(message)}</div>
      <button class="bell-banner-btn" type="button" onclick="this.parentElement.remove()">Dismiss</button>
    `;
    banner.classList.remove("is-hidden");
    // chime + vibration + notification
    playBellChime();
    try {
      navigator.vibrate?.([250, 120, 250]);
    } catch (_) {}
    if ("Notification" in window && Notification.permission === "granted") {
      try {
        new Notification("JomBas · Departure reminder", { body: message });
      } catch (_) {}
    } else if (isTest && "Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
  }

  // ------------------------------------------------------------------------
  // Interactive actions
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
    // Moving the user origin resumes auto boarding-stop detection
    state.manualBoardingStopId = null;
    $("btn-reset-stop").classList.add("is-hidden");
    drawUserMarker();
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
          "GPS permission denied — no problem! Click anywhere on the map instead.";
      },
      { enableHighAccuracy: true, timeout: 7000 }
    );
  }

  async function jumpToActiveLiveRoute() {
    const active =
      state.routes.find((r) => r.live_bus_count > 0 && r.route_id !== state.routeId) ||
      state.routes.find((r) => r.live_bus_count > 0);
    if (!active) return;
    if (state.demoMode) setMode(false);
    state.hasFitBoundsForRoute = null;
    state.routeId = active.route_id;
    updateRoutePickerLabel();
    await selectRoute(active.route_id, null);
  }

  function startAutoRefresh() {
    if (state.autoPollTimer) clearInterval(state.autoPollTimer);
    state.autoPollTimer = setInterval(() => {
      if (!state.demoMode) {
        refreshEta();
        loadSchedule(); // scheduler legs: refresh + pre-departure alerts (every 30s via 2nd tick)
      }
    }, 15000);
    // every other poll (30s): the loadSchedule above already covers it at 15s cadence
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
