/* ==========================================================================
   JomBas — Map-First Commute Controller & Interactive Leaflet Map
   Unified AI-first planner, single-source trip hero, spring mobile sheet.
   ========================================================================== */

(() => {
  const MAX_STATION_RADIUS_M = 350;

  const state = {
    routeId: "30000016",
    stopId: "12000802",
    userLat: 3.1282,
    userLon: 101.6512,
    locationSource: "default", // "gps" | "default"
    demoMode: false,
    replayTick: 0,
    simSpeed: 1,
    simulateRain: false,
    isRefreshing: false,
    // Trip planner state
    destination: null, // {type: 'stop'|'place', stop_id?, lat?, lon?, name}
    departTime: null, // MYT HH:MM
    usingNowTime: true,
    manualBoardingStopId: null,
    destMenuOpen: false,
    returnDrawerOpen: false,
    // Active scheduled leg ID (null = Live/Manual planner mode)
    activeScheduledId: null,
    scheduledLegs: [],
    alerted15: new Set(),
    alerted3: new Set(),
    // Modals & Popovers
    demoPopoverOpen: false,
    tripMoreOpen: false,
    altModalOpen: false,
    safeModalOpen: false,
    impactModalOpen: false,
    freqOpen: false,
    freqDay: null, // 'weekday' | 'weekend' (auto-detected from MYT on init)
    freqExpandedPeriod: null, // period id expanded for exact departure times
    // Missed-Bus Rescue
    lastAltResponse: null,
    // Ring the Bus Bell
    rideWatchActive: false,
    bellTriggered: false,
    gpsWatchId: null,
    wakeLock: null,
    rideTarget: null,
    // Safe Ride
    activeSafeToken: null,
    activeShareUrl: null,
    fakeCallTimer: null,
    fakeCallActive: false,
    fcRingOsc: null,
    // Impact
    impactRange: "day",
    // Data caches & timers
    routes: [],
    stops: [],
    routeStopsByRoute: {},
    lastEtaResponse: null,
    lastPlanResponse: null,
    autoPollTimer: null,
    replayTimer: null,
    destSearchTimer: null,
    hasFitBoundsForRoute: null,
    lastDisplayedLeaveTime: null,
  };

  const $ = (id) => document.getElementById(id);

  // Inline SVG icons for dynamic rows
  const ICONS = {
    walk: '<svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="5" r="2"/><path d="m10 22 1.5-5 2.5 2v3M9 11l3-2 3 3 3-1M11 9l-2 5-3 2"/></svg>',
    bus: '<svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 16V6a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3v10a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2Z"/><path d="M4 11h16M8 18v2M16 18v2"/></svg>',
    clock: '<svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
    flag: '<svg class="ico ico-xs" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 21V4h11l-2 4 2 4H5"/></svg>',
  };

  // Leaflet layers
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
    initMobileSheet();

    state.departTime = getCurrentMytHHMM(0);
    state.usingNowTime = true;
    $("depart-time-input").value = state.departTime;

    await Promise.all([loadRoutes(), preloadAllowedRouteStops()]);
    await selectRoute(state.routeId, state.stopId);
    renderPlannerSummary();
    await loadSchedule();
    startAutoRefresh();

    // Default starting position to real GPS when available & within 350m of a route stop
    requestUserGPS({ auto: true });

    // Ensure Leaflet fills viewport cleanly after layout settle
    setTimeout(() => map?.invalidateSize(), 120);
  }

  function initMap() {
    map = L.map("map", {
      center: [state.userLat, state.userLon],
      zoom: 14,
      zoomControl: true,
    });

    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap",
      maxZoom: 19,
    }).addTo(map);

    routePolylineLayer = L.layerGroup().addTo(map);
    stopDotsLayer = L.layerGroup().addTo(map);
    walkLineLayer = L.layerGroup().addTo(map);
    walkFromAlightLayer = L.layerGroup().addTo(map);
    busMarkersLayer = L.layerGroup().addTo(map);

    window.addEventListener("resize", () => {
      map?.invalidateSize();
    });
  }

  function bindEvents() {
    // Mode & Rain inside Demo popover
    $("btn-mode-live").addEventListener("click", () => setMode(false));
    $("btn-mode-replay").addEventListener("click", () => setMode(true));

    $("btn-toggle-rain").addEventListener("click", () => {
      state.simulateRain = !state.simulateRain;
      $("btn-toggle-rain").classList.toggle("is-on", state.simulateRain);
      updateDemoButtonState();
      showToast(
        state.simulateRain ? "Heavy rain simulation enabled (+walk & bus buffers)" : "Rain simulation turned off"
      );
      refreshEta();
    });

    // Focused 2-route switcher (T815 & T789)
    document.querySelectorAll(".route-switch-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const targetRoute = btn.dataset.routeId;
        if (!targetRoute || targetRoute === state.routeId) return;
        state.activeScheduledId = null;
        state.manualBoardingStopId = null;
        $("btn-reset-stop").classList.add("is-hidden");
        state.hasFitBoundsForRoute = null;
        state.routeId = targetRoute;
        updateRoutePickerLabel();
        renderTripTabs();
        renderQuickChips();
        renderFrequencyCard();
        await selectRoute(targetRoute, null);
        showToast(`Switched to Route ${routeShortNameFor(targetRoute)}`);
      });
    });

    // Frequency card toggle + Weekday / Weekend tabs
    $("btn-toggle-freq").addEventListener("click", () => {
      state.freqOpen = !state.freqOpen;
      $("freq-details").classList.toggle("is-hidden", !state.freqOpen);
      $("btn-toggle-freq").setAttribute("aria-expanded", String(state.freqOpen));
    });
    [$("btn-freq-weekday"), $("btn-freq-weekend")].forEach((tab) => {
      tab.addEventListener("click", () => {
        state.freqDay = tab.dataset.day;
        state.freqExpandedPeriod = null;
        renderFrequencyCard();
      });
    });

    $("btn-demo-menu").addEventListener("click", (e) => {
      e.stopPropagation();
      const next = !state.demoPopoverOpen;
      closeAllPopovers();
      toggleDemoPopover(next);
    });
    $("demo-popover").addEventListener("click", (e) => e.stopPropagation());

    $("btn-trip-more").addEventListener("click", (e) => {
      e.stopPropagation();
      const next = !state.tripMoreOpen;
      closeAllPopovers();
      toggleTripMorePopover(next);
    });

    $("trip-action-test-alert").addEventListener("click", () => {
      toggleTripMorePopover(false);
      if (state.activeScheduledId != null) testScheduledAlert(state.activeScheduledId);
    });

    $("trip-action-delete").addEventListener("click", async () => {
      toggleTripMorePopover(false);
      if (state.activeScheduledId != null) await deleteScheduledLeg(state.activeScheduledId);
    });

    // Global click-away & Escape handler
    document.addEventListener("click", (e) => {
      if (state.demoPopoverOpen && !e.target.closest(".demo-menu-wrap")) toggleDemoPopover(false);
      if (state.tripMoreOpen && !e.target.closest("#trip-more-wrap")) toggleTripMorePopover(false);
      if (state.destMenuOpen && !e.target.closest(".planner-to-wrap")) closeDestStopMenu();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeAllPopovers();
        if (state.altModalOpen) setAltModal(false);
        if (state.safeModalOpen) setSafeModal(false);
        if (state.impactModalOpen) setImpactModal(false);
        if (state.fakeCallActive) endFakeCall();
        closeDestStopMenu();
      }
    });

    // Structured Reachable-Stops Picker
    const destInput = $("dest-stop-input");
    destInput.addEventListener("focus", () => {
      if (window.innerWidth < 960 && sheetController) {
        sheetController.ensureExpanded();
      }
      openDestStopMenu("");
    });
    destInput.addEventListener("click", () => {
      openDestStopMenu("");
    });
    destInput.addEventListener("input", (e) => {
      const q = e.target.value.trim();
      if (state.destination && state.destination.name !== q) {
        $("btn-clear-dest").classList.add("is-hidden");
      }
      openDestStopMenu(q);
    });
    $("btn-toggle-stops").addEventListener("click", (e) => {
      e.stopPropagation();
      if (state.destMenuOpen) {
        closeDestStopMenu();
      } else {
        openDestStopMenu("");
        destInput.focus();
      }
    });

    $("btn-clear-dest").addEventListener("click", () => {
      destInput.value = "";
      state.activeScheduledId = null;
      clearDestination(true);
      openDestStopMenu("");
      destInput.focus();
    });

    $("btn-clear-trip").addEventListener("click", () => {
      state.activeScheduledId = null;
      destInput.value = "";
      clearDestination(true);
      renderTripTabs();
    });

    // Leave at time picker + Now reset
    $("depart-time-input").addEventListener("change", (e) => {
      if (e.target.value) {
        state.activeScheduledId = null;
        state.usingNowTime = false;
        state.departTime = e.target.value;
        $("btn-time-now").classList.remove("is-active");
        if (state.returnDrawerOpen && !$("return-time-input").value) {
          $("return-time-input").value = addMinutesToHHMM(state.departTime, 120);
        }
        renderTripTabs();
        refreshEta();
      }
    });

    $("btn-time-now").addEventListener("click", () => {
      state.activeScheduledId = null;
      state.usingNowTime = true;
      state.departTime = getCurrentMytHHMM(0);
      $("depart-time-input").value = state.departTime;
      $("btn-time-now").classList.add("is-active");
      renderTripTabs();
      refreshEta();
      showToast("Reset to current time (Now)");
    });

    // Return trip drawer & quick Plan-Return CTA
    $("btn-toggle-return").addEventListener("click", () => {
      toggleReturnDrawer(!state.returnDrawerOpen);
    });
    $("btn-plan-return").addEventListener("click", () => {
      toggleReturnDrawer(true);
      $("return-drawer").scrollIntoView({ behavior: "smooth", block: "nearest" });
      $("return-time-input").focus();
    });
    $("btn-plan-roundtrip").addEventListener("click", submitStructuredRoundTrip);

    // Quick stop chips rendered per active route (T815 vs T789)
    renderQuickChips();

    // Missed-bus rescue modal
    $("btn-missed-bus").addEventListener("click", () => setAltModal(!state.altModalOpen));
    $("btn-anomaly-alt")?.addEventListener("click", () => setAltModal(true));
    $("btn-close-alt").addEventListener("click", () => setAltModal(false));
    $("alt-backdrop").addEventListener("click", () => setAltModal(false));

    // Ring the Bus Bell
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

    // Saved trusted contact (localStorage only)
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

    // Reset boarding stop lock
    $("btn-reset-stop").addEventListener("click", () => {
      state.manualBoardingStopId = null;
      $("btn-reset-stop").classList.add("is-hidden");
      showToast("Boarding stop reset to auto");
      refreshEta();
    });

    // Map controls
    $("btn-refresh").addEventListener("click", forceRefreshApp);
    $("btn-gps-locate").addEventListener("click", () => requestUserGPS({ auto: false }));
    $("btn-recenter").addEventListener("click", recenterMap);
    $("btn-jump-live").addEventListener("click", jumpToActiveLiveRoute);

    // Simulation speed controls inside Demo popover
    document.querySelectorAll(".sim-speed-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const speed = Number(btn.dataset.speed) || 1;
        state.simSpeed = speed;
        document.querySelectorAll(".sim-speed-btn").forEach((b) =>
          b.classList.toggle("is-active", b === btn)
        );
        updateDemoButtonState();
        if (state.demoMode) {
          startSimTimer();
        }
        showToast(`Simulation speed: ${speed}×`);
      });
    });
  }

  function closeAllPopovers() {
    if (state.demoPopoverOpen) toggleDemoPopover(false);
    if (state.tripMoreOpen) toggleTripMorePopover(false);
  }

  function toggleDemoPopover(open) {
    state.demoPopoverOpen = open;
    $("demo-popover").classList.toggle("is-hidden", !open);
    $("btn-demo-menu").setAttribute("aria-expanded", String(open));
  }

  function toggleTripMorePopover(open) {
    state.tripMoreOpen = open;
    $("trip-more-popover").classList.toggle("is-hidden", !open);
    $("btn-trip-more").setAttribute("aria-expanded", String(open));
  }

  function updateDemoButtonState() {
    const activeLabels = [];
    if (state.demoMode) activeLabels.push(state.simSpeed > 1 ? `Sim ${state.simSpeed}×` : "Sim");
    if (state.simulateRain) activeLabels.push("Rain");
    const hasAny = activeLabels.length > 0;
    $("btn-demo-menu").classList.toggle("has-active", hasAny);
    $("demo-active-dot").classList.toggle("is-hidden", !hasAny);
    $("demo-menu-label").textContent = hasAny ? activeLabels.join(" + ") : "Demo";
  }

  // ------------------------------------------------------------------------
  // Sonner-Style Floating Toast Stack
  // ------------------------------------------------------------------------
  function showToast(message, variant = "default") {
    const stack = $("toast-stack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast-item ${variant === "warn" ? "is-warn" : ""}`;
    el.textContent = message;
    stack.appendChild(el);
    while (stack.children.length > 3) {
      stack.firstElementChild?.remove();
    }
    setTimeout(() => {
      el.classList.add("is-leaving");
      setTimeout(() => el.remove(), 200);
    }, 3000);
  }

  // ------------------------------------------------------------------------
  // Mobile 1:1 Draggable Bottom Sheet (Velocity Handoff + Rubber-Banding)
  // ------------------------------------------------------------------------
  let sheetController = null;

  function initMobileSheet() {
    const sheet = $("commuter-sheet");
    const grabber = $("sheet-grabber");
    if (!sheet || !grabber) return;

    const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    let sheetY = Math.round(window.innerHeight * 0.46);
    let velocity = 0;
    let animId = null;
    let dragging = false;
    let grabOffset = 0;
    let history = [];

    const getDetents = () => {
      const vh = window.innerHeight;
      return {
        full: Math.max(66, Math.round(vh * 0.1)),
        half: Math.round(vh * 0.46),
        peek: Math.max(240, vh - 210),
      };
    };

    const applyY = (y) => {
      sheetY = y;
      if (window.innerWidth < 960) {
        sheet.style.setProperty("--sheet-y", `${Math.round(y * 10) / 10}px`);
      } else {
        sheet.style.removeProperty("--sheet-y");
      }
    };

    const project = (vPxPerSec, decel = 0.996) =>
      ((vPxPerSec / 1000) * decel) / (1 - decel);

    const rubberband = (overshoot, dim = 180, c = 0.55) =>
      (overshoot * dim * c) / (dim + c * Math.abs(overshoot));

    const cancelSpring = () => {
      if (animId != null) {
        cancelAnimationFrame(animId);
        animId = null;
      }
    };

    const springTo = (target, initialVel = 0) => {
      cancelSpring();
      if (window.innerWidth >= 960) return;
      if (prefersReducedMotion.matches) {
        applyY(target);
        return;
      }

      // Critically damped for gentle moves, light bounce for fast flicks
      const dampingRatio = Math.abs(initialVel) > 380 ? 0.84 : 1.0;
      const response = 0.34;
      const omega = (2 * Math.PI) / response;
      const stiffness = omega * omega;
      const damping = 2 * dampingRatio * omega;

      let pos = sheetY;
      let vel = initialVel;
      let lastTime = performance.now();

      const step = (now) => {
        const dt = Math.min(0.032, (now - lastTime) / 1000);
        lastTime = now;
        const accel = -stiffness * (pos - target) - damping * vel;
        vel += accel * dt;
        pos += vel * dt;
        applyY(pos);

        if (Math.abs(pos - target) < 0.6 && Math.abs(vel) < 8) {
          applyY(target);
          animId = null;
          return;
        }
        animId = requestAnimationFrame(step);
      };
      animId = requestAnimationFrame(step);
    };

    grabber.addEventListener("pointerdown", (e) => {
      if (window.innerWidth >= 960) return;
      cancelSpring();
      dragging = true;
      grabber.setPointerCapture(e.pointerId);
      grabOffset = e.clientY - sheetY;
      velocity = 0;
      history = [{ y: e.clientY, t: performance.now() }];
    });

    grabber.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      const now = performance.now();
      history.push({ y: e.clientY, t: now });
      if (history.length > 5) history.shift();

      const detents = getDetents();
      let rawY = e.clientY - grabOffset;
      if (rawY < detents.full) {
        rawY = detents.full + rubberband(rawY - detents.full);
      } else if (rawY > detents.peek) {
        rawY = detents.peek + rubberband(rawY - detents.peek);
      }
      applyY(rawY);
    });

    const endDrag = () => {
      if (!dragging) return;
      dragging = false;
      const first = history[0];
      const last = history[history.length - 1];
      if (first && last && last.t > first.t) {
        velocity = ((last.y - first.y) / (last.t - first.t)) * 1000;
      } else {
        velocity = 0;
      }
      const detents = getDetents();
      const projected = sheetY + project(velocity);
      const stops = [detents.full, detents.half, detents.peek];
      const target = stops.reduce((best, s) =>
        Math.abs(s - projected) < Math.abs(best - projected) ? s : best
      );
      springTo(target, velocity);
    };

    grabber.addEventListener("pointerup", endDrag);
    grabber.addEventListener("pointercancel", endDrag);

    // Keyboard & tap toggle fallback
    grabber.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        const d = getDetents();
        const next = sheetY > d.half + 30 ? d.half : sheetY > d.full + 30 ? d.full : d.peek;
        springTo(next, 0);
      }
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth >= 960) {
        cancelSpring();
        sheet.style.removeProperty("--sheet-y");
      } else {
        const d = getDetents();
        applyY(Math.min(d.peek, Math.max(d.full, sheetY)));
      }
    });

    if (window.innerWidth < 960) {
      applyY(getDetents().half);
    }

    sheetController = {
      ensureExpanded() {
        const d = getDetents();
        if (sheetY > d.half + 20) springTo(d.half, 0);
      },
      snapToHalf() {
        if (window.innerWidth < 960) springTo(getDetents().half, 0);
      },
    };
  }

  // ------------------------------------------------------------------------
  // Focused 2-Route Switcher (T815 & T789) + Official Frequency Schedule
  // ------------------------------------------------------------------------
  const ALLOWED_ROUTE_IDS = new Set(["30000016", "T7890"]);

  // Frequency & departure tables from mypt.miraheze.org for T815 & T789
  const ROUTE_FREQUENCIES = {
    "30000016": {
      code: "T815",
      corridor: "MRT Phileo Damansara ⇄ Universiti Malaya",
      meta: "15.4 km · 30–60 min trip",
      hoursWeekday: "06:00–23:30",
      hoursWeekend: "06:00–23:30",
      sourceUrl: "https://mypt.miraheze.org/wiki/T815_(MRT_Feeder_Bus_route)#Frequency",
      weekday: [
        {
          id: "peak1",
          name: "Peak 1",
          window: "06:00 – 09:00",
          startH: 6,
          endH: 9,
          headway: "Every 15 min",
          times: ["06:00","06:15","06:30","06:45","07:00","07:15","07:30","07:45","08:00","08:15","08:30","08:45"],
        },
        {
          id: "off1",
          name: "Off Peak 1",
          window: "09:00 – 16:00",
          startH: 9,
          endH: 16,
          headway: "Every 20–30 min",
          times: ["09:00","09:20","09:40","10:00","10:30","11:00","11:30","12:00","12:20","12:40","13:00","13:20","13:40","14:00","14:20","14:40","15:00","15:20","15:40"],
        },
        {
          id: "peak2",
          name: "Peak 2",
          window: "16:00 – 20:00",
          startH: 16,
          endH: 20,
          headway: "Every 20 min",
          times: ["16:00","16:15","16:30","16:45","17:00","17:20","17:40","18:00","18:20","18:40","19:00","19:20","19:40"],
        },
        {
          id: "off2",
          name: "Off Peak 2",
          window: "20:00 – 22:00",
          startH: 20,
          endH: 22,
          headway: "Every 30 min",
          times: ["20:00","20:30","21:00","21:30"],
        },
        {
          id: "off3",
          name: "Off Peak 3",
          window: "22:00 – 23:30",
          startH: 22,
          endH: 23.55,
          headway: "Every 30 min",
          times: ["22:00","22:30","23:00","23:30"],
        },
      ],
      weekend: [
        {
          id: "peak1",
          name: "Peak 1",
          window: "06:00 – 09:00",
          startH: 6,
          endH: 9,
          headway: "Every 20 min",
          times: ["06:00","06:20","06:40","07:00","07:20","07:40","08:00","08:20","08:40"],
        },
        {
          id: "off1",
          name: "Off Peak 1",
          window: "09:00 – 16:00",
          startH: 9,
          endH: 16,
          headway: "Every 30 min",
          times: ["09:00","09:30","10:00","10:30","11:00","11:30","12:00","12:20","12:40","13:00","13:20","13:40","14:00","14:30","15:00","15:30"],
        },
        {
          id: "peak2",
          name: "Peak 2",
          window: "16:00 – 20:00",
          startH: 16,
          endH: 20,
          headway: "Every 30 min",
          times: ["16:00","16:30","17:00","17:30","18:00","18:30","19:00","19:30"],
        },
        {
          id: "off2",
          name: "Off Peak 2",
          window: "20:00 – 22:00",
          startH: 20,
          endH: 22,
          headway: "Every 30 min",
          times: ["20:00","20:30","21:00","21:30"],
        },
        {
          id: "off3",
          name: "Off Peak 3",
          window: "22:00 – 23:30",
          startH: 22,
          endH: 23.55,
          headway: "Every 30 min",
          times: ["22:00","22:30","23:00","23:30"],
        },
      ],
    },
    T7890: {
      code: "T789",
      corridor: "LRT Universiti ⇄ Universiti Malaya via Pantai Hillpark",
      meta: "9.2 km · 20–30 min trip",
      hoursWeekday: "05:45–23:30",
      hoursWeekend: "06:00–23:20",
      sourceUrl: "https://mypt.miraheze.org/wiki/T789_(Rapid_KL_bus_route)#Frequency",
      weekday: [
        {
          id: "peak1",
          name: "Peak 1",
          window: "05:45 – 09:00",
          startH: 5.75,
          endH: 9,
          headway: "Every 10 min",
          times: ["05:45","06:00","06:15","06:30","06:40","06:50","07:00","07:10","07:20","07:30","07:40","07:50","08:00","08:10","08:20","08:30","08:40","08:50"],
        },
        {
          id: "off1",
          name: "Off Peak 1",
          window: "09:00 – 16:00",
          startH: 9,
          endH: 16,
          headway: "Every 15 min",
          times: ["09:00","09:15","09:30","09:45","10:00","10:15","10:30","10:45","11:00","11:15","11:30","11:45","12:00","12:15","12:30","12:45","13:00","13:15","13:30","13:45","14:00","14:15","14:30","14:45","15:00","15:15","15:30","15:45"],
        },
        {
          id: "peak2",
          name: "Peak 2",
          window: "16:00 – 20:00",
          startH: 16,
          endH: 20,
          headway: "Every 15 min",
          times: ["16:00","16:15","16:30","16:45","17:00","17:15","17:30","17:45","18:00","18:15","18:30","18:45","19:00","19:15","19:30","19:45"],
        },
        {
          id: "off2",
          name: "Off Peak 2",
          window: "20:00 – 22:00",
          startH: 20,
          endH: 22,
          headway: "Every 15 min",
          times: ["20:00","20:15","20:30","20:45","21:00","21:15","21:30","21:45"],
        },
        {
          id: "off3",
          name: "Off Peak 3",
          window: "22:00 – 23:30",
          startH: 22,
          endH: 23.55,
          headway: "Every 15 min",
          times: ["22:00","22:15","22:30","22:45","23:00","23:15","23:30"],
        },
      ],
      weekend: [
        {
          id: "peak1",
          name: "Peak 1",
          window: "06:00 – 09:00",
          startH: 6,
          endH: 9,
          headway: "Every 20 min",
          times: ["06:00","06:20","06:40","07:00","07:20","07:40","08:00","08:20","08:40"],
        },
        {
          id: "off1",
          name: "Off Peak 1",
          window: "09:00 – 16:00",
          startH: 9,
          endH: 16,
          headway: "Every 20 min",
          times: ["09:00","09:20","09:40","10:00","10:20","10:40","11:00","11:20","11:40","12:00","12:20","12:40","13:00","13:20","13:40","14:00","14:20","14:40","15:00","15:20","15:40"],
        },
        {
          id: "peak2",
          name: "Peak 2",
          window: "16:00 – 20:00",
          startH: 16,
          endH: 20,
          headway: "Every 20 min",
          times: ["16:00","16:20","16:40","17:00","17:20","17:40","18:00","18:20","18:40","19:00","19:20","19:40"],
        },
        {
          id: "off2",
          name: "Off Peak 2",
          window: "20:00 – 22:00",
          startH: 20,
          endH: 22,
          headway: "Every 20 min",
          times: ["20:00","20:20","20:40","21:00","21:20","21:40"],
        },
        {
          id: "off3",
          name: "Off Peak 3",
          window: "22:00 – 23:20",
          startH: 22,
          endH: 23.38,
          headway: "Every 20 min",
          times: ["22:00","22:20","22:40","23:00","23:20"],
        },
      ],
    },
  };

  function getMytClockInfo() {
    const now = new Date();
    const myt = new Date(now.getTime() + (8 * 60 + now.getTimezoneOffset()) * 60000);
    const day = myt.getDay(); // 0=Sun, 6=Sat
    const nowMin = myt.getHours() * 60 + myt.getMinutes();
    return {
      isWeekend: day === 0 || day === 6,
      hourFloat: nowMin / 60,
      nowMin,
    };
  }

  function renderFrequencyCard() {
    const spec = ROUTE_FREQUENCIES[state.routeId] || ROUTE_FREQUENCIES["30000016"];
    const clock = getMytClockInfo();
    const todayKey = clock.isWeekend ? "weekend" : "weekday";
    const viewDay = state.freqDay || todayKey;

    const todayRows = spec[todayKey];
    const activeNow = todayRows.find((r) => clock.hourFloat >= r.startH && clock.hourFloat < r.endH);

    $("freq-now-value").textContent = activeNow ? `${activeNow.headway} now` : "Outside service hours";
    $("freq-now-period").textContent = activeNow
      ? `${clock.isWeekend ? "Weekend" : "Weekday"} · ${activeNow.name}`
      : "Closed";

    const hoursStr = clock.isWeekend ? spec.hoursWeekend : spec.hoursWeekday;
    $("freq-hours-line").textContent = `${spec.code} · ${hoursStr} · ${spec.meta}`;
    $("freq-corridor").textContent = `${spec.corridor} · ${spec.meta}`;
    $("freq-source-link").href = spec.sourceUrl;

    $("btn-freq-weekday").classList.toggle("is-active", viewDay === "weekday");
    $("btn-freq-weekend").classList.toggle("is-active", viewDay === "weekend");

    const expandedPeriodId = state.freqExpandedPeriod ?? (viewDay === todayKey && activeNow ? activeNow.id : null);

    // Find next upcoming departure time for today highlight
    let nextTimeStr = null;
    if (viewDay === todayKey) {
      for (const r of todayRows) {
        for (const tm of r.times || []) {
          const [hh, mm] = tm.split(":").map(Number);
          if (hh * 60 + mm >= clock.nowMin) {
            nextTimeStr = tm;
            break;
          }
        }
        if (nextTimeStr) break;
      }
    }

    const table = $("freq-table");
    table.innerHTML = "";
    const rows = spec[viewDay] || [];
    rows.forEach((r) => {
      const isCurrent = viewDay === todayKey && activeNow && activeNow.id === r.id;
      const isOpen = expandedPeriodId === r.id;

      const wrap = document.createElement("div");
      wrap.className = `freq-group ${isCurrent ? "is-now" : ""}`;

      const rowBtn = document.createElement("button");
      rowBtn.type = "button";
      rowBtn.className = `freq-row ${isCurrent ? "is-now" : ""}`;
      rowBtn.setAttribute("aria-expanded", String(isOpen));
      rowBtn.innerHTML = `
        <span class="freq-period-name">
          ${isCurrent ? '<span class="freq-now-dot" aria-hidden="true"></span>' : ""}
          ${escapeHtml(r.name)}
        </span>
        <span class="freq-window">${escapeHtml(r.window)}</span>
        <span class="freq-headway">${escapeHtml(r.headway)}</span>
      `;
      rowBtn.addEventListener("click", () => {
        state.freqExpandedPeriod = isOpen ? "" : r.id;
        renderFrequencyCard();
      });
      wrap.appendChild(rowBtn);

      if (isOpen && r.times && r.times.length) {
        const grid = document.createElement("div");
        grid.className = "freq-times-grid";
        grid.innerHTML = r.times
          .map((tm) => {
            const isNext = tm === nextTimeStr;
            return `<span class="freq-time-chip mono-num ${isNext ? "is-next" : ""}">${escapeHtml(tm)}</span>`;
          })
          .join("");
        wrap.appendChild(grid);
      }

      table.appendChild(wrap);
    });
  }

  async function loadRoutes() {
    try {
      const res = await fetch("/api/routes");
      const data = await res.json();
      // Keep only T815 and T789 in the commuter UI
      state.routes = (data.routes || []).filter((r) => ALLOWED_ROUTE_IDS.has(r.route_id));
      updateRoutePickerLabel();
      renderFrequencyCard();
    } catch (err) {
      console.error("Failed to load routes", err);
    }
  }

  function routeShortNameFor(routeId) {
    if (routeId === "30000016") return "T815";
    if (routeId === "T7890") return "T789";
    const r = state.routes.find((x) => x.route_id === routeId);
    return r ? r.route_short_name : routeId;
  }

  function updateRoutePickerLabel() {
    const code = routeShortNameFor(state.routeId);
    document.querySelectorAll(".route-switch-btn").forEach((btn) => {
      const rid = btn.dataset.routeId;
      btn.classList.toggle("is-active", rid === state.routeId);
      const rInfo = state.routes.find((x) => x.route_id === rid);
      const dot = document.getElementById(`dot-route-${rid}`);
      if (dot) dot.classList.toggle("is-hidden", !(rInfo && rInfo.live_bus_count > 0));
    });
    if (state.activeScheduledId == null) {
      $("hero-route-pill").textContent = code;
    }
    const chip = $("planner-from-route");
    if (chip) chip.textContent = code;
  }

  // ------------------------------------------------------------------------
  // Route & Stop Geometry
  // ------------------------------------------------------------------------
  async function selectRoute(routeId, preferredStopId) {
    state.routeId = ALLOWED_ROUTE_IDS.has(routeId) ? routeId : "30000016";
    updateRoutePickerLabel();
    renderQuickChips();
    renderFrequencyCard();

    try {
      const [stopsRes, shapeRes] = await Promise.all([
        fetch(`/api/routes/${encodeURIComponent(routeId)}/stops`),
        fetch(`/api/routes/${encodeURIComponent(routeId)}/shape`),
      ]);
      const stopsData = await stopsRes.json();
      const shapeData = await shapeRes.json();

      state.stops = stopsData.stops || [];
      state.routeStopsByRoute[state.routeId] = state.stops;
      if (
        state.destination &&
        state.stops.length &&
        nearestStopInfo(state.destination.lat, state.destination.lon, state.stops).distM > MAX_STATION_RADIUS_M
      ) {
        $("dest-stop-input").value = "";
        clearDestination(false);
      }
      if (!state.manualBoardingStopId) {
        renderStopAuto(stopsData.stops || [], preferredStopId);
      }
      drawRouteGeometry(shapeData.shapes || []);
      highlightTargetStop();
      await refreshEta();
      if (state.destMenuOpen) openDestStopMenu($("dest-stop-input")?.value || "");
      if (state.returnDrawerOpen) populateReturnStopOptions();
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
  // Data Refresh & Unified Rendering
  // ------------------------------------------------------------------------
  async function refreshEta() {
    if (!state.routeId || !state.stopId) return;
    try {
      const planRes = await fetchPlan();
      if (planRes && planRes.boarding_stop) {
        if (
          state.manualBoardingStopId &&
          planRes.boarding_stop.stop_id !== state.manualBoardingStopId
        ) {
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

      state.lastPlanResponse = planRes || null;
      renderUnifiedTripHero();

      const shouldHighlight =
        data.decision?.state === "too_late" ||
        (planRes?.match?.stop_wait_min ?? 0) > 20 ||
        (data.upcoming_buses || []).length === 0 ||
        Boolean(data.schedule_anomaly);
      $("btn-missed-bus").classList.toggle("is-attention", shouldHighlight);

      const nowMyt = new Date(
        Date.now() + 8 * 3600 * 1000 + new Date().getTimezoneOffset() * 60000
      );
      const night = nowMyt.getHours() >= 19 || nowMyt.getHours() < 6;
      $("btn-safe-ride").classList.toggle("is-night", night);

      if (state.altModalOpen) refreshAlternatives();
    } catch (err) {
      console.error("ETA fetch error", err);
      renderErrorState("Temporary timeout contacting ETA engine. Retrying shortly…");
    }
  }

  function fetchPlan() {
    const activeLeg = getActiveScheduledLeg();
    if (state.usingNowTime && !activeLeg) {
      state.departTime = getCurrentMytHHMM(0);
      const timeInput = $("depart-time-input");
      if (timeInput && document.activeElement !== timeInput) {
        timeInput.value = state.departTime;
      }
    }
    const params = new URLSearchParams({
      route_id: state.routeId,
      user_lat: String(state.userLat),
      user_lon: String(state.userLon),
      // Use live "now" when tracking current time, else exact HH:MM target
      depart_time: activeLeg?.recommended_leave_myt || (state.usingNowTime ? "now" : state.departTime || "now"),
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

  function getActiveScheduledLeg() {
    if (state.activeScheduledId == null) return null;
    return state.scheduledLegs.find((x) => x.id === state.activeScheduledId) || null;
  }

  function setHeroLeaveValue(text) {
    const el = $("leave-time-value");
    if (state.lastDisplayedLeaveTime !== text) {
      el.textContent = text;
      el.classList.remove("is-updating");
      void el.offsetWidth;
      el.classList.add("is-updating");
      state.lastDisplayedLeaveTime = text;
    }
  }

  function applyStatusTag(el, matchType, noLiveNearTerm = false) {
    if (!matchType) {
      el.classList.add("is-hidden");
      return;
    }
    if (matchType === "Live GPS") {
      el.textContent = "Live GPS";
      el.className = "status-tag tag-live";
    } else if (matchType.includes("Replay")) {
      el.textContent = "Simulated";
      el.className = "status-tag tag-replay";
    } else if (noLiveNearTerm) {
      el.textContent = "No live bus · Timetable";
      el.className = "status-tag tag-slow";
    } else if (matchType.includes("Scheduled")) {
      el.textContent = "Timetable";
      el.className = "status-tag tag-scheduled";
    } else {
      el.textContent = matchType;
      el.className = "status-tag tag-scheduled";
    }
    el.classList.remove("is-hidden");
  }

  // Single-source-of-truth Trip Hero renderer (either Active Scheduled Leg OR Live Plan)
  function renderUnifiedTripHero() {
    const activeLeg = getActiveScheduledLeg();
    const plan = state.lastPlanResponse;
    const moreWrap = $("trip-more-wrap");
    const gapBox = $("trip-gap-warning");
    const nudgeEl = $("plan-nudge");
    const destRow = $("hero-dest-row");
    const nowSec = Math.floor(Date.now() / 1000);
    const liveCount = (state.lastEtaResponse?.upcoming_buses || []).length;

    if (activeLeg) {
      // Scheduled AI Leg View — zero conflicting numbers!
      const rawLabel = (activeLeg.leg_label || "").trim();
      const prettyLabel =
        rawLabel && rawLabel.toLowerCase() !== "trip"
          ? rawLabel.charAt(0).toUpperCase() + rawLabel.slice(1)
          : "";
      const routeShort =
        activeLeg.route_short_name || routeShortNameFor(activeLeg.route_id || state.routeId);
      const isLiveMatch = activeLeg.match_type === "Live GPS";
      const isNearTerm =
        activeLeg.bus_departure_ts &&
        Math.abs(activeLeg.bus_departure_ts - nowSec) <= 45 * 60;
      const noLiveNow = !state.demoMode && !isLiveMatch && Boolean(isNearTerm) && liveCount === 0;

      $("hero-eyebrow").textContent = noLiveNow
        ? "Timetable estimate"
        : prettyLabel
          ? `Leave by · ${prettyLabel}`
          : "Leave by";
      $("hero-route-pill").textContent = routeShort;
      applyStatusTag($("leave-time-badge"), activeLeg.match_type || "Scheduled", noLiveNow);

      setHeroLeaveValue(activeLeg.recommended_leave_myt || "—");
      $("hero-time-sub").textContent = activeLeg.bus_departure_myt
        ? `Bus ${activeLeg.bus_departure_myt}`
        : "";

      $("boarding-stop-value").textContent = activeLeg.boarding_stop_name || "Detecting…";
      $("btn-reset-stop").classList.add("is-hidden");

      if (activeLeg.dest_name) {
        const alightStop = activeLeg.alighting_stop_name;
        const hasDifferentStop =
          alightStop && alightStop.toLowerCase() !== activeLeg.dest_name.toLowerCase();
        $("hero-dest-value").textContent = hasDifferentStop
          ? `${activeLeg.dest_name} (alight ${alightStop})`
          : activeLeg.dest_name;
        destRow.classList.remove("is-hidden");
      } else {
        destRow.classList.add("is-hidden");
      }

      // Overflow menu actions wired to active scheduled leg
      moreWrap.classList.remove("is-hidden");
      $("trip-action-ics").href = `/api/schedule/${activeLeg.id}/ics`;

      // Gap warning from AI scheduler
      if (activeLeg.gap_warning && activeLeg.next_bus_myt) {
        $("trip-gap-text").textContent = `Miss ${activeLeg.bus_departure_myt} → next bus ${activeLeg.next_bus_myt} (+${activeLeg.gap_to_next_min} min wait)`;
        gapBox.classList.remove("is-hidden");
      } else {
        gapBox.classList.add("is-hidden");
      }

      const farWalkDist = plan?.walk_from_alight?.distance_m || 0;
      if (noLiveNow) {
        nudgeEl.textContent = `No live ${routeShort} GPS bus detected right now — timetable estimate only. Check Missed bus? or wait for a live bus pin.`;
        nudgeEl.classList.remove("is-hidden");
      } else if (farWalkDist > 1200) {
        const kmStr = (Math.round(farWalkDist / 100) / 10).toFixed(1);
        nudgeEl.textContent = `Nearest bus stop is ~${kmStr} km from ${activeLeg.dest_name || "destination"} — consider MRT/LRT or Grab for the last stretch.`;
        nudgeEl.classList.remove("is-hidden");
      } else {
        nudgeEl.classList.add("is-hidden");
      }

      // Render matching walk/ride timeline (anchored to the scheduled leg's bus time)
      renderItinerarySteps(plan, activeLeg);
    } else if (plan) {
      // Live / Manual Planner View
      const match = plan.match || {};
      const routeShort = routeShortNameFor(plan.route_id || state.routeId);
      const isLiveMatch = match.match_type === "Live GPS";
      const isNearTerm =
        !match.bus_arrival_ts || Math.abs(match.bus_arrival_ts - nowSec) <= 45 * 60;
      const noLiveNow = !state.demoMode && !isLiveMatch && isNearTerm && liveCount === 0;

      $("hero-eyebrow").textContent = noLiveNow ? "Timetable estimate" : "Leave by";
      $("hero-route-pill").textContent = routeShort;
      applyStatusTag($("leave-time-badge"), match.match_type || "", noLiveNow);

      const leaveText = match.optimal_leave_myt || match.bus_arrival_myt || "—";
      setHeroLeaveValue(leaveText);

      if (match.bus_arrival_myt && match.bus_arrival_myt !== leaveText) {
        const waitText =
          match.stop_wait_min != null && match.stop_wait_min >= 0
            ? ` · ~${match.stop_wait_min} min wait`
            : "";
        $("hero-time-sub").textContent = `Bus ${match.bus_arrival_myt}${waitText}`;
      } else {
        $("hero-time-sub").textContent = "";
      }

      $("boarding-stop-value").textContent = plan.boarding_stop
        ? plan.boarding_stop.stop_name
        : "Detecting…";
      $("btn-reset-stop").classList.toggle("is-hidden", !state.manualBoardingStopId);

      if (state.destination?.name) {
        $("hero-dest-value").textContent = state.destination.name;
        destRow.classList.remove("is-hidden");
      } else {
        destRow.classList.add("is-hidden");
      }

      moreWrap.classList.add("is-hidden");
      gapBox.classList.add("is-hidden");

      const farWalkDist = plan?.walk_from_alight?.distance_m || 0;
      if (noLiveNow) {
        nudgeEl.textContent = `No live ${routeShort} GPS bus detected right now — timetable estimate only. Check Missed bus? or wait for a live bus pin.`;
        nudgeEl.classList.remove("is-hidden");
      } else if (farWalkDist > 1200) {
        const kmStr = (Math.round(farWalkDist / 100) / 10).toFixed(1);
        nudgeEl.textContent = `Nearest bus stop is ~${kmStr} km from ${state.destination?.name || "destination"} — consider MRT/LRT or Grab for the last stretch.`;
        nudgeEl.classList.remove("is-hidden");
      } else if (match.nudge) {
        nudgeEl.textContent = match.nudge;
        nudgeEl.classList.remove("is-hidden");
      } else {
        nudgeEl.classList.add("is-hidden");
      }

      renderItinerarySteps(plan, null);
    } else {
      $("hero-eyebrow").textContent = "Leave by";
      setHeroLeaveValue("—");
      $("hero-time-sub").textContent = "";
      $("plan-itinerary").innerHTML = "";
      moreWrap.classList.add("is-hidden");
      gapBox.classList.add("is-hidden");
      nudgeEl.classList.add("is-hidden");
    }

    // Update planner From bar & Plan-Return CTA
    renderPlannerSummary();
    const returnCta = $("btn-plan-return");
    if (returnCta) {
      const isViewingReturn = (activeLeg?.leg_label || "").toLowerCase() === "return";
      returnCta.classList.toggle("is-hidden", !state.destination || isViewingReturn);
    }

    // Update map boarding marker, walk polylines, bell watch button, and last-bus banners
    if (plan) {
      if (plan.boarding_stop) highlightTargetStopFromPlan(plan);
      drawWalkGeometryFromPlan(plan);
      renderRideWatchButton();
      const routeShort = routeShortNameFor(plan.route_id || state.routeId);
      renderLastBusBanners(plan, routeShort);
    }
  }

  function renderItinerarySteps(plan, activeLeg) {
    const box = $("plan-itinerary");
    box.innerHTML = "";
    const rows = [];

    if (plan && Array.isArray(plan.itinerary)) {
      for (const step of plan.itinerary) {
        if (step.step === "arrive") continue;
        const isWalk = step.step === "walk" || step.step === "walk_final";
        rows.push({
          kind: isWalk ? "walk" : "bus",
          label: step.label,
        });
      }
    }

    if (activeLeg) {
      // Keep bus departure consistent with the scheduled leg
      if (activeLeg.bus_departure_myt) {
        rows.push({
          kind: "clock",
          label: `Bus ${activeLeg.route_short_name || ""} departs ${activeLeg.bus_departure_myt}`,
        });
      }
      if (activeLeg.target_time_myt) {
        rows.push({
          kind: "flag",
          label: `Target ${activeLeg.target_time_myt}`,
          strong: true,
        });
      }
    } else if (plan) {
      const match = plan.match || {};
      if (match.bus_arrival_myt) {
        const safeWait =
          match.stop_wait_min != null && match.stop_wait_min >= 0
            ? `~${match.stop_wait_min} min wait`
            : null;
        rows.push({
          kind: "clock",
          label: `Bus ${match.license_plate || "scheduled"} at ${match.bus_arrival_myt}`,
          extra: safeWait,
        });
      }
      if (plan.arrival_myt) {
        rows.push({
          kind: "flag",
          label: `Arrive ~${plan.arrival_myt}`,
          strong: true,
        });
      }
    }

    rows.forEach((r) => {
      const row = document.createElement("div");
      row.className = `plan-step ${r.kind === "bus" ? "is-bus" : ""} ${r.strong ? "is-strong" : ""}`;
      row.innerHTML = `
        <span class="plan-step-dot" aria-hidden="true">${ICONS[r.kind] || ICONS.clock}</span>
        <span class="plan-step-label">${escapeHtml(r.label)}</span>
        ${r.extra ? `<span class="plan-step-wait">${escapeHtml(r.extra)}</span>` : ""}
      `;
      box.appendChild(row);
    });
  }

  // ------------------------------------------------------------------------
  // Structured Reachable-Stops Picker & Quick Stop Chips
  // ------------------------------------------------------------------------
  const STOP_ALIAS_HINTS = [
    { match: "PERPUSTAKAAN UM", alias: "UM Central · Library" },
    { match: "SAINS KOMPUTER", alias: "FSKTM / FCSIT" },
    { match: "DEWAN TUNKU CANSELOR", alias: "DTC UM" },
    { match: "PHILEO DAMANSARA", alias: "MRT Phileo · Eastin" },
    { match: "LRT UNIVERSITI", alias: "KL Gateway · LRT" },
    { match: "PANTAI HILLPARK", alias: "Centrio Pantai Hillpark" },
    { match: "KOLEJ KEDIAMAN PERTAMA", alias: "KK1" },
    { match: "KOLEJ KEDIAMAN KEEMPAT", alias: "KK4" },
    { match: "KOLEJ KEDIAMAN KELIMA", alias: "KK5 · KK8 · KK12" },
    { match: "KOLEJ KEDIAMAN KESEPULUH", alias: "KK10 · KK13" },
    { match: "PUSAT SUKAN", alias: "Varsity Lake · Sports" },
    { match: "ASASI SAINS", alias: "PASUM" },
    { match: "KEJURUTERAAN", alias: "Engineering (FK)" },
  ];

  const ROUTE_QUICK_CHIPS = {
    "30000016": [
      { label: "Perpustakaan UM", match: "PERPUSTAKAAN UM" },
      { label: "MRT Phileo", match: "PHILEO DAMANSARA" },
      { label: "FSKTM", match: "SAINS KOMPUTER" },
      { label: "DTC", match: "DEWAN TUNKU CANSELOR" },
    ],
    T7890: [
      { label: "LRT Universiti", match: "LRT UNIVERSITI" },
      { label: "Perpustakaan UM", match: "PERPUSTAKAAN UM" },
      { label: "Pantai Hillpark", match: "PANTAI HILLPARK" },
      { label: "DTC", match: "DEWAN TUNKU CANSELOR" },
    ],
  };

  function getCurrentMytHHMM(offsetMinutes = 0) {
    const nowMs = Date.now() + offsetMinutes * 60000;
    const now = new Date(nowMs);
    const myt = new Date(now.getTime() + (8 * 60 + now.getTimezoneOffset()) * 60000);
    return `${String(myt.getHours()).padStart(2, "0")}:${String(myt.getMinutes()).padStart(2, "0")}`;
  }

  function addMinutesToHHMM(hhmm, deltaMin) {
    if (!hhmm || !hhmm.includes(":")) return getCurrentMytHHMM(deltaMin);
    const [h, m] = hhmm.split(":").map(Number);
    if (!Number.isFinite(h) || !Number.isFinite(m)) return getCurrentMytHHMM(deltaMin);
    const total = (((h * 60 + m + deltaMin) % 1440) + 1440) % 1440;
    return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
  }

  function getStopAliasHint(stopName) {
    const upper = (stopName || "").toUpperCase();
    for (const row of STOP_ALIAS_HINTS) {
      if (upper.includes(row.match)) return row.alias;
    }
    return "";
  }

  function renderQuickChips() {
    const box = $("quick-chips");
    if (!box) return;
    const chips = ROUTE_QUICK_CHIPS[state.routeId] || ROUTE_QUICK_CHIPS["30000016"];
    box.innerHTML = "";
    chips.forEach((c) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "quick-chip";
      btn.textContent = c.label;
      btn.addEventListener("click", () => applyQuickDestination(c.match, c.label));
      box.appendChild(btn);
    });
  }

  function nearestStopInfo(lat, lon, stops = state.stops) {
    if (!stops || !stops.length || lat == null || lon == null) {
      return { stop: null, distM: Infinity };
    }
    let bestStop = null;
    let bestDist = Infinity;
    for (const s of stops) {
      const d = distanceMeters(lat, lon, s.lat, s.lon);
      if (d < bestDist) {
        bestDist = d;
        bestStop = s;
      }
    }
    return { stop: bestStop, distM: bestDist };
  }

  async function preloadAllowedRouteStops() {
    await Promise.all(
      Array.from(ALLOWED_ROUTE_IDS).map(async (rid) => {
        if (state.routeStopsByRoute[rid]?.length) return;
        try {
          const res = await fetch(`/api/routes/${encodeURIComponent(rid)}/stops`);
          if (!res.ok) return;
          const data = await res.json();
          state.routeStopsByRoute[rid] = data.stops || [];
        } catch (err) {
          console.warn("Could not preload stops for", rid, err);
        }
      })
    );
  }

  function getReachableStopsForRoute(routeId, fromLat, fromLon, preferredBoardStopId = null) {
    const allStops =
      (state.routeStopsByRoute[routeId] && state.routeStopsByRoute[routeId].length
        ? state.routeStopsByRoute[routeId]
        : null) || (routeId === state.routeId ? state.stops : []);
    const routeCode = routeShortNameFor(routeId);
    if (!allStops.length) {
      return { routeId, routeCode, boardStop: null, boardWalkDistM: Infinity, stops: [] };
    }

    let boardStop = preferredBoardStopId
      ? allStops.find((s) => s.stop_id === preferredBoardStopId) || null
      : null;
    let boardWalkDistM = Infinity;
    if (boardStop) {
      boardWalkDistM = distanceMeters(fromLat, fromLon, boardStop.lat, boardStop.lon);
    } else {
      const nearest = nearestStopInfo(fromLat, fromLon, allStops);
      boardStop = nearest.stop || allStops[0];
      boardWalkDistM = nearest.distM;
    }

    const shapeStops = allStops
      .filter((s) => s.shape_id === boardStop.shape_id)
      .sort((a, b) => a.stop_sequence - b.stop_sequence);
    const totalShapeDist = shapeStops.length
      ? Math.max(shapeStops[shapeStops.length - 1].dist_along_shape_m || 0, 1)
      : 1;
    const boardIdx = shapeStops.findIndex(
      (s) => s.stop_id === boardStop.stop_id && s.stop_sequence === boardStop.stop_sequence
    );

    const bestByStopId = new Map();
    shapeStops.forEach((s, idx) => {
      if (s.stop_id === boardStop.stop_id) return;
      const isForward = s.stop_sequence > boardStop.stop_sequence;
      const distM = isForward
        ? Math.max(0, (s.dist_along_shape_m || 0) - (boardStop.dist_along_shape_m || 0))
        : Math.max(0, totalShapeDist - (boardStop.dist_along_shape_m || 0)) +
          Math.max(0, s.dist_along_shape_m || 0);
      const stopsAway = isForward
        ? Math.max(1, idx - boardIdx)
        : Math.max(1, shapeStops.length - boardIdx + idx);
      const existing = bestByStopId.get(s.stop_id);
      if (!existing || distM < existing.distM) {
        const estRideMin = Math.max(1, Math.round(distM / 300.0 + stopsAway * 0.35));
        bestByStopId.set(s.stop_id, {
          stop_id: s.stop_id,
          stop_name: s.stop_name,
          lat: s.lat,
          lon: s.lon,
          routeId,
          routeCode,
          boardStopId: boardStop.stop_id,
          distM,
          stopsAway,
          estRideMin,
          isWrap: !isForward,
          aliasHint: getStopAliasHint(s.stop_name),
        });
      }
    });

    const ordered = Array.from(bestByStopId.values()).sort((a, b) => a.distM - b.distM);
    return { routeId, routeCode, boardStop, boardWalkDistM, stops: ordered };
  }

  function renderPlannerSummary() {
    const fromEl = $("planner-from-name");
    const routeChip = $("planner-from-route");
    if (!fromEl || !routeChip) return;

    const code = routeShortNameFor(state.routeId);
    routeChip.textContent = code;
    const activeLeg = getActiveScheduledLeg();
    const boardName =
      activeLeg?.boarding_stop_name ||
      state.lastPlanResponse?.boarding_stop?.stop_name ||
      state.stops.find((s) => s.stop_id === state.stopId)?.stop_name ||
      "Detecting nearest stop…";
    fromEl.textContent = boardName;
  }

  function buildReachableGroups(filterText = "") {
    const q = filterText.trim().toLowerCase();
    const primary = getReachableStopsForRoute(
      state.routeId,
      state.userLat,
      state.userLon,
      state.manualBoardingStopId || state.stopId
    );
    const matchesQuery = (item) =>
      !q ||
      item.stop_name.toLowerCase().includes(q) ||
      item.aliasHint.toLowerCase().includes(q) ||
      item.routeCode.toLowerCase().includes(q);

    const primaryStops = primary.stops.filter(matchesQuery);
    const primaryIds = new Set(primary.stops.map((s) => s.stop_id));
    const groups = [
      {
        title: `Reachable on ${primary.routeCode} (from ${primary.boardStop?.stop_name || "nearest stop"})`,
        routeId: primary.routeId,
        stops: primaryStops,
      },
    ];

    for (const rid of ALLOWED_ROUTE_IDS) {
      if (rid === state.routeId) continue;
      const other = getReachableStopsForRoute(rid, state.userLat, state.userLon, null);
      if (other.boardWalkDistM <= MAX_STATION_RADIUS_M && other.stops.length) {
        const extraStops = other.stops
          .filter((s) => !primaryIds.has(s.stop_id))
          .filter(matchesQuery);
        if (extraStops.length) {
          groups.push({
            title: `Also reachable via ${other.routeCode} (walk ${Math.round(other.boardWalkDistM)}m to ${other.boardStop?.stop_name || "stop"})`,
            routeId: rid,
            stops: extraStops,
          });
        }
      }
    }

    return groups;
  }

  function openDestStopMenu(filterText = "") {
    const box = $("dest-stop-menu");
    const input = $("dest-stop-input");
    if (!box || !input) return;

    const groups = buildReachableGroups(filterText);
    box.innerHTML = "";
    let totalRendered = 0;

    groups.forEach((g) => {
      if (!g.stops.length) return;
      const head = document.createElement("div");
      head.className = "dest-group-header";
      head.textContent = g.title;
      box.appendChild(head);

      g.stops.forEach((s) => {
        totalRendered += 1;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.role = "option";
        const isSelected =
          state.destination?.stop_id === s.stop_id && g.routeId === state.routeId;
        btn.className = `dest-stop-item ${isSelected ? "is-selected" : ""}`;
        const subText = s.aliasHint ? `${s.aliasHint}` : `Route ${s.routeCode} stop`;
        btn.innerHTML = `
          <span class="dest-stop-left">
            <span class="dest-name">${escapeHtml(s.stop_name)}</span>
            <span class="dest-sub">${escapeHtml(subText)}</span>
          </span>
          <span class="dest-stop-meta">
            ${g.routeId !== state.routeId ? `<span class="dest-stop-route-pill">${escapeHtml(s.routeCode)}</span>` : ""}
            <span>${s.stopsAway} stop${s.stopsAway === 1 ? "" : "s"} · ~${s.estRideMin}m</span>
          </span>
        `;
        btn.addEventListener("click", () => selectReachableStopItem(s));
        box.appendChild(btn);
      });
    });

    if (!totalRendered) {
      const empty = document.createElement("div");
      empty.className = "dest-empty-note";
      empty.textContent = filterText
        ? `No reachable stops matching "${filterText}"`
        : "Loading reachable stops…";
      box.appendChild(empty);
    }

    state.destMenuOpen = true;
    box.classList.remove("is-hidden");
    input.setAttribute("aria-expanded", "true");
  }

  function closeDestStopMenu() {
    const box = $("dest-stop-menu");
    const input = $("dest-stop-input");
    state.destMenuOpen = false;
    if (box) box.classList.add("is-hidden");
    if (input) input.setAttribute("aria-expanded", "false");
  }

  async function selectReachableStopItem(item) {
    closeDestStopMenu();
    state.activeScheduledId = null;
    renderTripTabs();

    if (item.routeId && item.routeId !== state.routeId) {
      state.manualBoardingStopId = null;
      $("btn-reset-stop").classList.add("is-hidden");
      state.hasFitBoundsForRoute = null;
      state.routeId = item.routeId;
      await selectRoute(item.routeId, item.boardStopId || null);
      showToast(`Switched to Route ${item.routeCode} → ${item.stop_name}`);
    }

    chooseDestination(
      {
        type: "stop",
        stop_id: item.stop_id,
        name: item.stop_name,
        lat: item.lat,
        lon: item.lon,
      },
      item.stop_name
    );
  }

  function applyQuickDestination(stopMatch, label) {
    const info = getReachableStopsForRoute(
      state.routeId,
      state.userLat,
      state.userLon,
      state.manualBoardingStopId || state.stopId
    );
    const upper = (stopMatch || "").toUpperCase();
    const target =
      info.stops.find((s) => s.stop_name.toUpperCase().includes(upper)) ||
      (state.stops.find((s) => s.stop_name.toUpperCase().includes(upper)) || null);
    if (!target) {
      showToast(`${label} is not reachable on this route`, "warn");
      return;
    }
    state.activeScheduledId = null;
    renderTripTabs();
    if (
      chooseDestination(
        {
          type: "stop",
          stop_id: target.stop_id,
          name: target.stop_name,
          lat: target.lat,
          lon: target.lon,
        },
        target.stop_name
      )
    ) {
      showToast(`Routing to ${target.stop_name}`);
    }
  }

  function chooseDestination(r, sourceQuery) {
    if (r && r.lat != null && r.lon != null && state.stops.length) {
      const info = nearestStopInfo(r.lat, r.lon, state.stops);
      if (info.distM > MAX_STATION_RADIUS_M) {
        const currentCode = routeShortNameFor(state.routeId);
        let otherRouteHint = "";
        for (const rid of ALLOWED_ROUTE_IDS) {
          if (rid === state.routeId) continue;
          const otherStops = state.routeStopsByRoute[rid] || [];
          const otherInfo = nearestStopInfo(r.lat, r.lon, otherStops);
          if (otherInfo.distM <= MAX_STATION_RADIUS_M) {
            otherRouteHint = ` — switch to ${routeShortNameFor(rid)} (${Math.round(otherInfo.distM)}m from ${otherInfo.stop.stop_name})`;
            break;
          }
        }
        showToast(
          `${r.name} is ${Math.round(info.distM)}m from the nearest ${currentCode} stop (max 350m allowed${otherRouteHint}).`,
          "warn"
        );
        return false;
      }
    }
    state.destination = { ...r, sourceInput: sourceQuery };
    state.bellTriggered = false;
    dismissBell();
    $("dest-stop-input").value = r.name;
    $("btn-clear-dest").classList.remove("is-hidden");
    closeDestStopMenu();
    if (state.returnDrawerOpen) populateReturnStopOptions();
    drawDestinationMarker();
    refreshEta();
    return true;
  }

  function clearDestination(refocus) {
    state.destination = null;
    $("btn-clear-dest").classList.add("is-hidden");
    $("btn-plan-return")?.classList.add("is-hidden");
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
        html: `<div class="dest-pin-marker" aria-hidden="true">
          <svg viewBox="0 0 24 30" width="28" height="36">
            <path d="M12 1C6.48 1 2 5.48 2 11c0 7.15 10 18 10 18s10-10.85 10-18c0-5.52-4.48-10-10-10z" fill="#0b8a5e" stroke="#ffffff" stroke-width="2"/>
            <circle cx="12" cy="11" r="3.6" fill="#ffffff"/>
          </svg>
        </div>`,
        iconSize: [28, 36],
        iconAnchor: [14, 34],
        tooltipAnchor: [0, -32],
      }),
      zIndexOffset: 700,
    })
      .bindTooltip(`Destination: ${state.destination.name}`, { direction: "top" })
      .addTo(map);
    map.panTo(pos, { animate: true });
  }

  // ------------------------------------------------------------------------
  // ETA & Approaching Bus List Rendering
  // ------------------------------------------------------------------------
  function renderEtaResponse(data) {
    const count = (data.upcoming_buses || []).length;
    $("buses-count-label").textContent = `${count} approaching`;

    const isReplay = data.mode === "replay";
    $("map-live-dot").classList.toggle("is-replay", isReplay);
    const locText = state.locationSource === "gps" ? "Your GPS location" : "Using your location";
    $("user-coord-hint").textContent =
      `${isReplay ? "Simulated" : "Live"} · ${data.generated_at_myt} · ${locText}`;

    const anyLiveRoute = state.routes.find(
      (r) => r.live_bus_count > 0 && r.route_id !== state.routeId
    );
    $("btn-jump-live").classList.toggle(
      "is-hidden",
      !(data.mode === "live" && count === 0 && Boolean(anyLiveRoute))
    );

    renderScheduleAnomaly(data.schedule_anomaly || null);
    renderBusList(data);
  }

  function renderScheduleAnomaly(anomaly) {
    const banner = $("schedule-anomaly-banner");
    const pill = $("freq-anomaly-pill");
    if (!banner || !pill) return;
    if (!anomaly) {
      banner.classList.add("is-hidden");
      banner.classList.remove("is-high");
      pill.classList.add("is-hidden");
      return;
    }
    banner.classList.toggle("is-high", anomaly.severity === "high");
    $("schedule-anomaly-title").textContent = anomaly.title || "Timetable discrepancy detected";
    $("schedule-anomaly-msg").textContent = anomaly.message || "";
    banner.classList.remove("is-hidden");
    pill.textContent = anomaly.scheduled_myt ? `${anomaly.scheduled_myt} missing/late` : "Timetable alert";
    pill.classList.remove("is-hidden");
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
            ${data.excluded_buses_count > 0 ? `(${data.excluded_buses_count} passed or opposite direction.)` : ""}
          </p>
          <div class="empty-state-actions">
            <button id="btn-inline-replay" class="action-btn is-primary" type="button">
              Run Simulated Bus
            </button>
            ${
              anyLiveRoute
                ? `<button id="btn-inline-live" class="action-btn" type="button">Switch to ${escapeHtml(anyLiveRoute.route_short_name)} (${anyLiveRoute.live_bus_count} live)</button>`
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
          ? '<span class="tag tag-replay">Simulated</span>'
          : '<span class="tag tag-live">Live</span>'
      );
      if (b.possible_traffic_delay) tags.push('<span class="tag tag-slow">Slow</span>');
      if (b.is_stale) tags.push('<span class="tag tag-stale">Stale</span>');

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
          <span class="bus-speed mono-num">${b.v_effective_kmh} km/h</span>
        </div>
      `;
      list.appendChild(row);
    });
  }

  function renderErrorState(message) {
    setHeroLeaveValue("—");
    $("plan-itinerary").innerHTML = `<div class="plan-step"><span class="plan-step-label">${escapeHtml(message)}</span></div>`;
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
        radius: 4.5,
        color: "#0057b8",
        fillColor: "#ffffff",
        fillOpacity: 1,
        weight: 2,
      });
      dot.bindTooltip(`${s.stop_name}`, { direction: "top", offset: [0, -6] });
      dot.on("click", () => {
        state.activeScheduledId = null;
        state.manualBoardingStopId = s.stop_id;
        $("btn-reset-stop").classList.remove("is-hidden");
        $("boarding-stop-value").textContent = s.stop_name;
        renderTripTabs();
        showToast(`Boarding stop locked: ${s.stop_name}`);
        refreshEta();
      });
      dot.addTo(stopDotsLayer);
    });

    if (bounds.length && state.hasFitBoundsForRoute !== state.routeId) {
      map.fitBounds(bounds, { padding: [36, 36], maxZoom: 15 });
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
    const label = state.locationSource === "gps" ? "Your location (GPS)" : "Your location";
    userMarker = L.marker([state.userLat, state.userLon], {
      draggable: false,
      icon: L.divIcon({
        className: "",
        html: `<div class="user-person-marker" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="17" height="17">
            <circle cx="12" cy="7" r="3.6" fill="#ffffff"/>
            <path d="M5.5 20.5a6.5 6.5 0 0 1 13 0" fill="#ffffff"/>
          </svg>
        </div>`,
        iconSize: [30, 30],
        iconAnchor: [15, 15],
        tooltipAnchor: [0, -16],
      }),
      zIndexOffset: 600,
    })
      .bindTooltip(label, { direction: "top" })
      .addTo(map);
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
        color: "#0b8a5e",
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
      ? '<span class="tag tag-replay">Simulated</span>'
      : up
        ? '<span class="tag tag-live">Live</span>'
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
        `Updated ${up.ping_age_sec}s ago`,
      ]
        .map((r) => `<div>${escapeHtml(r)}</div>`)
        .join("");
      return `${header}<div class="bus-popup-body">${rows}</div>`;
    }
    const ageSec = Math.max(0, Math.round(Date.now() / 1000 - v.timestamp));
    return `${header}<div class="bus-popup-body">
      <div>Passed boarding stop or opposite direction</div>
      <div>Updated ${ageSec}s ago</div>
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
    if (open) refreshAlternatives();
  }

  async function refreshAlternatives() {
    const activeLeg = getActiveScheduledLeg();
    const params = new URLSearchParams({
      route_id: state.routeId,
      user_lat: String(state.userLat),
      user_lon: String(state.userLon),
      depart_time: activeLeg?.recommended_leave_myt || state.departTime || "now",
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
    const routeShort = routeShortNameFor(data.route_id || state.routeId);

    const options = [];
    if (nextBus.available) options.push({ key: "bus", ts: nextBus.eta_destination_ts, cost: nextBus.cost_rm });
    if (umBus.available) options.push({ key: "um", ts: umBus.eta_destination_ts, cost: umBus.cost_rm });
    if (grab.available) options.push({ key: "grab", ts: grab.eta_destination_ts, cost: grab.cost_rm });
    const fastestKey = options.length > 1 ? options.reduce((a, b) => (a.ts <= b.ts ? a : b)).key : null;
    const cheapestKey = options.length > 1 ? options.reduce((a, b) => (a.cost <= b.cost ? a : b)).key : null;

    cardsBox.appendChild(
      buildAltCard({
        title: `Next Bus (${routeShort})`,
        badge: nextBus.source_badge || "Timetable",
        badgeCls: badgeClassFor(nextBus.source_badge),
        fastest: fastestKey === "bus",
        cheapest: cheapestKey === "bus",
        available: nextBus.available,
        unavailableReason: nextBus.reason,
        rows: nextBus.available
          ? [
              `${nextBus.license_plate || "Scheduled"} at ${nextBus.bus_arrival_myt}`,
              `Wait ~${nextBus.wait_min} min · ${nextBus.boarding_stop}`,
              `Arrive ~${nextBus.eta_destination_myt} · Leave ${nextBus.optimal_leave_myt}`,
            ]
          : [],
        fareLabel: nextBus.fare_label,
      })
    );

    cardsBox.appendChild(
      buildAltCard({
        title: umBus.available ? `UM Shuttle ${umBus.route_code}` : "UM Shuttle",
        badge: "Free shuttle",
        badgeCls: "tag-um",
        fastest: fastestKey === "um",
        cheapest: cheapestKey === "um",
        available: umBus.available,
        unavailableReason: umBus.reason || (hasDest ? null : "Set a destination to check UM Shuttle"),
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
        title: "GrabCar",
        badge: "Estimated",
        badgeCls: "tag-estimated",
        fastest: fastestKey === "grab",
        cheapest: cheapestKey === "grab",
        available: grab.available,
        unavailableReason: grab.reason || (hasDest ? null : "Set a destination for a Grab estimate"),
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
      .map((r) => `<span>${escapeHtml(r)}</span>`)
      .join("");

    card.innerHTML = `
      <div class="alt-card-head">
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
          : `<div class="alt-rows"><span>${escapeHtml(opts.unavailableReason || "Not available")}</span></div>`
      }
    `;
    return card;
  }

  // ------------------------------------------------------------------------
  // Ring the Bus Bell (Ride Watch)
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

    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }

    try {
      navigator.wakeLock
        ?.request("screen")
        .then((lock) => {
          state.wakeLock = lock;
        })
        .catch(() => {});
    } catch (_) {}

    if (navigator.geolocation) {
      state.gpsWatchId = navigator.geolocation.watchPosition(
        (pos) => {
          const d = distanceMeters(
            pos.coords.latitude,
            pos.coords.longitude,
            state.rideTarget.lat,
            state.rideTarget.lon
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
    showToast(`Watching distance to ${alight.stop_name}`);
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
    const span = btn.querySelector("span");
    if (state.rideWatchActive) {
      if (span) span.textContent = "Watching stop";
      btn.classList.remove("is-primary");
      btn.classList.add("is-watching");
    } else {
      if (span) span.textContent = "On the bus";
      btn.classList.add("is-primary");
      btn.classList.remove("is-watching");
    }
  }

  function updateRideWatchBar(distM) {
    if (!state.rideWatchActive || !state.rideTarget) return;
    $("ride-watch-bar").classList.remove("is-hidden");
    const dLabel = distM != null ? `${(distM / 1000).toFixed(1)} km` : "…";
    $("ride-watch-text").textContent = `${dLabel} to ${state.rideTarget.name}`;
  }

  function updateReplayRideWatch(etaData) {
    if (!state.rideWatchActive || !state.rideTarget || !state.demoMode) return;
    const bus = (etaData.upcoming_buses || [])[0];
    if (!bus) return;
    const vehicles = (etaData.all_route_vehicles || []).find(
      (v) => v.vehicle_id === bus.vehicle_id
    );
    if (!vehicles) return;
    const d = distanceMeters(
      vehicles.lat,
      vehicles.lon,
      state.rideTarget.lat,
      state.rideTarget.lon
    );
    updateRideWatchBar(d);
    if (d <= 400) triggerBell(false, d);
  }

  function triggerBell(isTest, distM) {
    if (state.bellTriggered && !isTest) return;
    if (!isTest) state.bellTriggered = true;
    const name = state.rideTarget?.name || "your stop";
    const dLabel = distM != null ? `~${Math.round(distM)} m away` : "approaching";

    $("bell-banner-sub").textContent = `Approaching ${name} (${dLabel})`;
    $("bell-banner").classList.remove("is-hidden");

    try {
      navigator.vibrate?.([250, 120, 250, 120, 400]);
    } catch (_) {}

    playBellChime();

    if ("Notification" in window && Notification.permission === "granted") {
      try {
        new Notification("JomBas · Ring the bus bell", {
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
      tone(880, 0, 0.2);
      tone(660, 0.2, 0.2);
    } catch (_) {}
  }

  function dismissBell() {
    $("bell-banner").classList.add("is-hidden");
    if (state.rideWatchActive) stopRideWatch(false);
    state.bellTriggered = false;
  }

  // ------------------------------------------------------------------------
  // Last-Bus Banners (Night Relevance Only)
  // ------------------------------------------------------------------------
  function renderLastBusBanners(plan, routeShortName) {
    const lb = plan.last_bus;
    const banner = $("lastbus-banner");
    const returnBanner = $("return-lastbus-banner");

    if (lb && lb.missed_last_bus) {
      banner.innerHTML = `
        <span>Last ${escapeHtml(routeShortName)} bus (~${lb.last_bus_time_myt}) has ended for tonight</span>
        <button id="btn-lastbus-grab" class="lastbus-action" type="button">Check Grab</button>
      `;
      banner.classList.remove("is-hidden");
      const grabBtn = $("btn-lastbus-grab");
      if (grabBtn) grabBtn.addEventListener("click", () => setAltModal(true));
    } else if (lb && lb.warn_outbound) {
      banner.innerHTML = `
        <span>Last ${escapeHtml(routeShortName)} bus tonight: ~${lb.last_bus_time_myt} MYT · leave by ${lb.leave_by_myt}</span>
      `;
      banner.classList.remove("is-hidden");
    } else {
      banner.classList.add("is-hidden");
    }

    const rb = plan.return_last_bus;
    if (rb && rb.available) {
      returnBanner.innerHTML = `
        <span>Last ${escapeHtml(routeShortName)} bus back: ~${rb.last_bus_time_myt} from ${escapeHtml(rb.boarding_stop_name)}</span>
      `;
      returnBanner.classList.remove("is-hidden");
    } else {
      returnBanner.classList.add("is-hidden");
    }
  }

  // ------------------------------------------------------------------------
  // Safe Ride Suite
  // ------------------------------------------------------------------------
  function setSafeModal(open) {
    state.safeModalOpen = open;
    $("safe-ride-modal").classList.toggle("is-hidden", !open);
    $("safe-backdrop").classList.toggle("is-hidden", !open);
    if (open) updateEmergencyReadout();
  }

  function currentPlanFacts() {
    const plan = state.lastPlanResponse;
    const route = routeShortNameFor(state.routeId);
    const bus = (state.lastEtaResponse?.upcoming_buses || []).find((b) => !b.is_stale);
    return {
      routeShort: route,
      plate: bus?.license_plate || null,
      boarding:
        plan?.boarding_stop?.stop_name ||
        state.stops.find((s) => s.stop_id === state.stopId)?.stop_name ||
        "—",
      alighting: plan?.alighting_stop?.stop_name || state.destination?.name || null,
      etaArrivalMyt: plan?.arrival_myt || plan?.match?.bus_arrival_myt || null,
      etaArrivalTs: plan?.arrival_ts || plan?.match?.bus_arrival_ts || null,
    };
  }

  function updateEmergencyReadout() {
    const facts = currentPlanFacts();
    $("er-route-val").textContent = facts.plate
      ? `Rapid KL ${facts.routeShort} · Plate ${facts.plate}`
      : `Rapid KL ${facts.routeShort} · No live plate`;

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

    const phone = ($("safe-contact-phone").value || "").replace(/\D/g, "");
    const name = ($("safe-contact-name").value || "").trim() || "Roommate";
    const dial = $("dial-contact");
    if (phone.length >= 9) {
      dial.classList.remove("is-hidden");
      dial.href = `tel:${phone}`;
      dial.textContent = `Call ${name}`;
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
      showToast("Set a destination first so your ride status can be shared.", "warn");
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

      const phone = normalizeWaPhone($("safe-contact-phone").value);
      const msg = `I'm on Rapid KL ${facts.routeShort}${facts.plate ? ` (Plate ${facts.plate})` : ""} from ${facts.boarding} to ${facts.alighting}, arriving ~${facts.etaArrivalMyt}. Track me live: ${state.activeShareUrl}`;
      if (phone) {
        window.open(`https://wa.me/${phone}?text=${encodeURIComponent(msg)}`, "_blank", "noopener");
      } else {
        copyToClipboard(msg);
        showToast("Live ride message copied to clipboard");
      }
    } catch (err) {
      console.error("safe ride create error", err);
      showToast("Could not create live share link", "warn");
    }
  }

  function copyShareLink() {
    if (state.activeShareUrl) {
      copyToClipboard(state.activeShareUrl);
      showToast("Live ride link copied");
    }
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
    state.activeSafeToken = null;
    state.activeShareUrl = null;
    $("share-active-row").classList.add("is-hidden");
    $("btn-start-share").classList.remove("is-hidden");
    setSafeModal(false);
    showToast("Marked arrived safely");
    promptLogImpactTrip();
  }

  async function getSOSLocation() {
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
      window.open(`https://wa.me/${phone}?text=${encodeURIComponent(msg)}`, "_blank", "noopener");
    } else {
      copyToClipboard(msg);
      showToast("SOS message copied — add a WhatsApp contact to open directly");
    }
  }

  async function copySOSMessage() {
    copyToClipboard(await buildSOSMessage());
    showToast("SOS message copied");
  }

  // ------------------------------------------------------------------------
  // Fake Call
  // ------------------------------------------------------------------------
  function startFakeCall() {
    state.fakeCallActive = true;
    $("fake-call-overlay").classList.remove("is-hidden");
    $("fc-countdown").classList.remove("is-hidden");
    $("fc-countdown").textContent = "Incoming call in 5s… (tap to ring now)";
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
  // Impact Report Modal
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
      renderImpact(await res.json());
    } catch (err) {
      console.error("impact fetch error", err);
    }
  }

  function renderImpact(data) {
    $("impact-wait").textContent = `${Math.round(data.total_wait_saved_min)} min`;
    $("impact-wait-sub").textContent =
      data.avg_wait_min != null ? `avg wait ${data.avg_wait_min} min` : "no waits logged yet";
    $("impact-money").textContent = `RM ${data.total_money_saved_rm.toFixed(2)}`;
    $("impact-co2").textContent = `${data.total_co2_saved_kg.toFixed(2)} kg`;
    $("impact-co2-sub").textContent = `≈ ${data.phone_charges_equiv} phone charges`;

    const tripsBox = $("impact-trips");
    if (!data.recent_trips.length) {
      tripsBox.innerHTML = '<div class="impact-empty">No trips in this range yet — log your ride above.</div>';
      return;
    }
    tripsBox.innerHTML = data.recent_trips
      .map((t) => {
        const when = new Date((t.created_at + 8 * 3600) * 1000)
          .toISOString()
          .slice(0, 16)
          .replace("T", " ");
        const outcome = t.outcome === "caught" ? "✓" : "✕";
        const money =
          t.money_saved_rm != null ? ` · RM ${t.money_saved_rm.toFixed(2)} saved` : "";
        return `<div class="impact-trip-row">
          <span class="impact-trip-outcome is-${t.outcome}">${outcome}</span>
          <span class="impact-trip-route">${escapeHtml(t.route_short_name || t.route_id)}</span>
          <span class="impact-trip-detail">${escapeHtml(t.boarding_stop_name || "")} → ${escapeHtml(t.alighting_stop_name || "")}${money}</span>
          <span class="impact-trip-time mono-num">${when}</span>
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

    if (state.lastAltResponse?.grab?.available) {
      payload.grab_est_rm = state.lastAltResponse.grab.price_low_rm;
      payload.distance_km = state.lastAltResponse.grab.distance_km;
    }
    if (payload.distance_km == null && plan?.alighting_stop) {
      const bs = plan.boarding_stop;
      const as = plan.alighting_stop;
      payload.distance_km = round1(distanceMeters(bs.lat, bs.lon, as.lat, as.lon) / 1000);
    }

    try {
      const res = await fetch("/api/checkins", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadImpact();
      showToast("Trip logged to your impact report");
    } catch (err) {
      console.error("log trip error", err);
      showToast("Could not log trip", "warn");
    }
  }

  function promptLogImpactTrip() {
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
      ].join("\n");
      copyToClipboard(report);
      showToast("Impact report copied as Markdown");
    } catch (err) {
      console.error("copy report error", err);
    }
  }

  // ------------------------------------------------------------------------
  // Structured Outbound + Return Trip Scheduler (Single-Card Leg Switcher)
  // ------------------------------------------------------------------------
  function toggleReturnDrawer(open) {
    state.returnDrawerOpen = Boolean(open);
    $("return-drawer")?.classList.toggle("is-hidden", !state.returnDrawerOpen);
    const btn = $("btn-toggle-return");
    if (btn) {
      btn.classList.toggle("is-active", state.returnDrawerOpen);
      btn.setAttribute("aria-expanded", String(state.returnDrawerOpen));
    }
    if (state.returnDrawerOpen) {
      populateReturnStopOptions();
      const rtInput = $("return-time-input");
      if (rtInput && !rtInput.value) {
        const base = state.usingNowTime ? getCurrentMytHHMM(0) : state.departTime || getCurrentMytHHMM(0);
        rtInput.value = addMinutesToHHMM(base, 120);
      }
    }
  }

  function populateReturnStopOptions() {
    const sel = $("return-stop-select");
    if (!sel) return;
    const boardStopId = state.lastPlanResponse?.boarding_stop?.stop_id || state.stopId;
    const fromLat = state.destination?.lat ?? state.userLat;
    const fromLon = state.destination?.lon ?? state.userLon;
    const info = getReachableStopsForRoute(
      state.routeId,
      fromLat,
      fromLon,
      state.destination?.stop_id || null
    );

    const options = [];
    const seen = new Set();
    const boardStop = state.stops.find((s) => s.stop_id === boardStopId);
    if (boardStop) {
      seen.add(boardStop.stop_id);
      options.push({
        stop_id: boardStop.stop_id,
        label: `${boardStop.stop_name} (Start stop)`,
      });
    }
    info.stops.forEach((s) => {
      if (seen.has(s.stop_id)) return;
      seen.add(s.stop_id);
      options.push({
        stop_id: s.stop_id,
        label: `${s.stop_name} (~${s.estRideMin} min)`,
      });
    });

    sel.innerHTML = "";
    options.forEach((o) => {
      const opt = document.createElement("option");
      opt.value = o.stop_id;
      opt.textContent = o.label;
      sel.appendChild(opt);
    });
    if (boardStop) sel.value = boardStop.stop_id;
  }

  async function submitStructuredRoundTrip() {
    const destStopId =
      state.destination?.stop_id || state.lastPlanResponse?.alighting_stop?.stop_id || null;
    if (!state.destination || !destStopId) {
      showToast("Pick a destination stop first", "warn");
      openDestStopMenu("");
      $("dest-stop-input")?.focus();
      return;
    }

    const retStopId = $("return-stop-select")?.value || state.stopId;
    const retTime = $("return-time-input")?.value || addMinutesToHHMM(getCurrentMytHHMM(0), 120);
    const outTime = state.usingNowTime ? "now" : state.departTime || "now";

    const btn = $("btn-plan-roundtrip");
    btn.disabled = true;
    btn.textContent = "Planning…";
    try {
      const res = await fetch("/api/schedule/plan-trip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          route_id: state.routeId,
          user_lat: state.userLat,
          user_lon: state.userLon,
          dest_stop_id: destStopId,
          depart_time: outTime,
          return_trip: true,
          return_dest_stop_id: retStopId,
          return_depart_time: retTime,
          return_route_id: state.routeId,
          simulate_rain: state.simulateRain,
          save: true,
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const validLegs = (data.legs || []).filter((l) => !l.error);

      if (!validLegs.length) {
        const firstErr = (data.legs || [])[0]?.error || "Could not plan round trip";
        showToast(firstErr, "warn");
        return;
      }

      await loadSchedule();
      const firstId = (data.saved_ids || [])[0];
      if (firstId != null) {
        await activateScheduledLeg(firstId);
      }
      toggleReturnDrawer(false);
      const retLeg = (data.legs || []).find((l) => l.leg_label === "Return");
      if (retLeg?.error) {
        showToast(`Outbound planned, but return warning: ${retLeg.error}`, "warn");
      } else {
        showToast("Planned outbound & return trip — switch tabs below");
      }
      sheetController?.snapToHalf();
    } catch (err) {
      console.error("round trip error", err);
      showToast("Could not plan round trip right now", "warn");
    } finally {
      btn.disabled = false;
      btn.textContent = "Plan round trip";
    }
  }

  async function loadSchedule() {
    try {
      const res = await fetch("/api/schedule?user_id=web-commuter");
      if (!res.ok) return;
      const data = await res.json();
      state.scheduledLegs = data.trips || [];

      // If previously selected leg was deleted/expired, fall back cleanly
      if (
        state.activeScheduledId != null &&
        !state.scheduledLegs.some((x) => x.id === state.activeScheduledId)
      ) {
        state.activeScheduledId = null;
      }

      renderTripTabs();
      renderUnifiedTripHero();
      checkPreDepartureAlerts();
    } catch (err) {
      console.error("schedule fetch error", err);
    }
  }

  function renderTripTabs() {
    const wrap = $("trip-tabs-wrap");
    const box = $("trip-tabs");
    if (!state.scheduledLegs.length) {
      wrap.classList.add("is-hidden");
      box.innerHTML = "";
      return;
    }

    wrap.classList.remove("is-hidden");
    box.innerHTML = "";

    // First tab: Live Now
    const liveTab = document.createElement("button");
    liveTab.type = "button";
    liveTab.role = "tab";
    liveTab.className = `trip-tab ${state.activeScheduledId == null ? "is-active" : ""}`;
    liveTab.setAttribute("aria-selected", String(state.activeScheduledId == null));
    liveTab.innerHTML = '<span class="trip-tab-dot" aria-hidden="true"></span><span>Live now</span>';
    liveTab.addEventListener("click", () => {
      state.activeScheduledId = null;
      renderTripTabs();
      renderUnifiedTripHero();
      refreshEta();
    });
    box.appendChild(liveTab);

    // One compact tab per saved scheduled leg
    for (const t of state.scheduledLegs) {
      const tab = document.createElement("button");
      tab.type = "button";
      tab.role = "tab";
      tab.className = `trip-tab ${state.activeScheduledId === t.id ? "is-active" : ""}`;
      tab.setAttribute("aria-selected", String(state.activeScheduledId === t.id));
      const shortDest = (t.dest_name || t.leg_label || "Trip").split(" ").slice(0, 2).join(" ");
      const timeTag = t.bus_departure_myt ? ` · ${t.bus_departure_myt}` : "";
      tab.textContent = `${shortDest}${timeTag}`;
      tab.addEventListener("click", () => activateScheduledLeg(t.id));
      box.appendChild(tab);
      if (state.activeScheduledId === t.id) {
        requestAnimationFrame(() =>
          tab.scrollIntoView({ behavior: "smooth", inline: "nearest", block: "nearest" })
        );
      }
    }
  }

  async function activateScheduledLeg(tripId) {
    const t = state.scheduledLegs.find((x) => x.id === tripId);
    if (!t) return;
    state.activeScheduledId = t.id;
    renderTripTabs();

    // Switch route if scheduled leg belongs to another route
    if (t.route_id && t.route_id !== state.routeId) {
      state.routeId = t.route_id;
      state.hasFitBoundsForRoute = null;
      await selectRoute(t.route_id, null);
    }

    state.destination = {
      type: t.dest_stop_id ? "stop" : "place",
      stop_id: t.dest_stop_id || undefined,
      name: t.dest_name,
      lat: t.dest_lat,
      lon: t.dest_lon,
      sourceInput: t.dest_name || "",
    };
    $("dest-stop-input").value = t.dest_name || "";
    $("btn-clear-dest").classList.remove("is-hidden");
    if (t.recommended_leave_myt) {
      state.usingNowTime = false;
      state.departTime = t.recommended_leave_myt;
      $("depart-time-input").value = t.recommended_leave_myt;
      $("btn-time-now").classList.remove("is-active");
    }

    drawDestinationMarker();
    if (t.origin_lat && t.dest_lat) {
      map.fitBounds(
        [
          [t.origin_lat, t.origin_lon],
          [t.dest_lat, t.dest_lon],
        ],
        { padding: [64, 64], maxZoom: 15 }
      );
    }

    renderUnifiedTripHero();
    await refreshEta();
  }

  async function deleteScheduledLeg(tripId) {
    try {
      await fetch(`/api/schedule/${tripId}`, { method: "DELETE" });
      if (state.activeScheduledId === tripId) {
        state.activeScheduledId = null;
      }
      await loadSchedule();
      showToast("Planned trip removed");
      refreshEta();
    } catch (err) {
      console.error("delete schedule error", err);
    }
  }

  function testScheduledAlert(tripId) {
    const t = state.scheduledLegs.find((x) => x.id === tripId);
    if (!t) return;
    const gap = t.gap_to_next_min ? ` — next bus after is +${t.gap_to_next_min} min later.` : ".";
    fireSchedulerAlert(
      `Heads up: Leave at ${t.recommended_leave_myt} for ${t.route_short_name} to ${t.dest_name}${gap}`,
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
        const gap = t.gap_to_next_min ? ` — next bus after is +${t.gap_to_next_min} min later.` : ".";
        fireSchedulerAlert(
          `Heads up: Leave at ${t.recommended_leave_myt} for ${t.route_short_name} to ${t.dest_name}${gap}`,
          false
        );
      }
      if (delta <= 3 * 60 && delta > -60 && !state.alerted3.has(t.id)) {
        state.alerted3.add(t.id);
        fireSchedulerAlert(
          `Leave now for ${t.route_short_name} at ${t.boarding_stop_name}.`,
          false
        );
      }
    }
  }

  function fireSchedulerAlert(message, isTest) {
    const slot = $("scheduler-alert-slot");
    if (!slot) return;
    slot.innerHTML = "";
    const banner = document.createElement("div");
    banner.id = "scheduler-alert-banner";
    banner.className = "alert-banner is-bell";
    banner.innerHTML = `
      <div class="alert-banner-copy"><strong>${escapeHtml(message)}</strong></div>
      <button class="banner-action-btn" type="button">Dismiss</button>
    `;
    banner.querySelector("button").addEventListener("click", () => banner.remove());
    slot.appendChild(banner);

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
  // Interactive Controls (Simulate, Location, Polling)
  // ------------------------------------------------------------------------
  function startSimTimer() {
    if (state.replayTimer) {
      clearInterval(state.replayTimer);
      state.replayTimer = null;
    }
    const speedCfg = {
      1: { intervalMs: 2500, step: 1 },
      2: { intervalMs: 1250, step: 1 },
      4: { intervalMs: 650, step: 1 },
      8: { intervalMs: 650, step: 2 },
    }[state.simSpeed] || { intervalMs: 2500, step: 1 };

    state.replayTimer = setInterval(() => {
      if (!state.demoMode) return;
      state.replayTick = (state.replayTick + speedCfg.step) % 48;
      refreshEta();
    }, speedCfg.intervalMs);
  }

  function setMode(isReplay) {
    state.demoMode = isReplay;
    $("btn-mode-live").classList.toggle("is-active", !isReplay);
    $("btn-mode-replay").classList.toggle("is-active", isReplay);
    $("sim-speed-section").classList.toggle("is-hidden", !isReplay);
    updateDemoButtonState();

    if (state.replayTimer) {
      clearInterval(state.replayTimer);
      state.replayTimer = null;
    }

    if (isReplay) {
      startSimTimer();
      showToast("Simulated bus running — adjust speed in Demo menu");
    }

    refreshEta();
  }

  function setUserLocation(lat, lon, source = "default") {
    state.userLat = Number(lat.toFixed(5));
    state.userLon = Number(lon.toFixed(5));
    state.locationSource = source;
    state.manualBoardingStopId = null;
    $("btn-reset-stop").classList.add("is-hidden");
    drawUserMarker();
    refreshEta();
  }

  function requestUserGPS(options = {}) {
    const { auto = false } = options;
    if (!navigator.geolocation) {
      if (!auto) {
        showToast("Geolocation unavailable — using default UM stop", "warn");
      }
      return;
    }
    $("gps-btn-label").textContent = "Locating…";
    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        const lat = pos.coords.latitude;
        const lon = pos.coords.longitude;
        await preloadAllowedRouteStops();

        const currentInfo = nearestStopInfo(lat, lon, state.stops);
        if (currentInfo.distM <= MAX_STATION_RADIUS_M) {
          $("gps-btn-label").textContent = "GPS On";
          setUserLocation(lat, lon, "gps");
          if (!auto) {
            recenterMap();
            showToast("Using your GPS location");
          }
          return;
        }

        // Check if GPS is within 350m of another allowed route (T815 <-> T789)
        let bestAltRid = null;
        let bestAltDist = Infinity;
        for (const rid of ALLOWED_ROUTE_IDS) {
          if (rid === state.routeId) continue;
          const info = nearestStopInfo(lat, lon, state.routeStopsByRoute[rid] || []);
          if (info.distM < bestAltDist) {
            bestAltDist = info.distM;
            bestAltRid = rid;
          }
        }

        if (bestAltRid && bestAltDist <= MAX_STATION_RADIUS_M) {
          $("gps-btn-label").textContent = "GPS On";
          state.userLat = Number(lat.toFixed(5));
          state.userLon = Number(lon.toFixed(5));
          state.locationSource = "gps";
          state.manualBoardingStopId = null;
          state.activeScheduledId = null;
          state.hasFitBoundsForRoute = null;
          state.routeId = bestAltRid;
          renderTripTabs();
          await selectRoute(bestAltRid, null);
          if (!auto) recenterMap();
          showToast(`Switched to Route ${routeShortNameFor(bestAltRid)} near your GPS location`);
          return;
        }

        const minOverall = Math.min(currentInfo.distM, bestAltDist);
        $("gps-btn-label").textContent = "GPS";
        const distNote = Number.isFinite(minOverall)
          ? `${Math.round(minOverall)}m away`
          : "out of range";
        showToast(
          `Your GPS is ${distNote} (>350m from T815/T789 stops). Keeping default campus stop.`,
          "warn"
        );
      },
      () => {
        $("gps-btn-label").textContent = "GPS";
        if (!auto) {
          showToast("Location permission unavailable — using default UM stop", "warn");
        }
      },
      { enableHighAccuracy: true, timeout: 7000 }
    );
  }

  async function forceRefreshApp() {
    if (state.isRefreshing) return;
    state.isRefreshing = true;
    const btn = $("btn-refresh");
    btn?.classList.add("is-spinning");
    try {
      await loadRoutes();
      const [stopsRes, shapeRes] = await Promise.all([
        fetch(`/api/routes/${encodeURIComponent(state.routeId)}/stops`),
        fetch(`/api/routes/${encodeURIComponent(state.routeId)}/shape`),
      ]);
      if (stopsRes.ok) {
        const stopsData = await stopsRes.json();
        state.stops = stopsData.stops || [];
        state.routeStopsByRoute[state.routeId] = state.stops;
      }
      if (shapeRes.ok) {
        const shapeData = await shapeRes.json();
        drawRouteGeometry(shapeData.shapes || []);
      }
      drawUserMarker();
      if (state.destination) drawDestinationMarker();
      renderFrequencyCard();
      await Promise.all([refreshEta(), loadSchedule()]);
      map?.invalidateSize();
      showToast("Refreshed live map & departures");
    } catch (err) {
      console.error("Manual refresh failed", err);
      showToast("Could not refresh right now — retrying", "warn");
    } finally {
      state.isRefreshing = false;
      btn?.classList.remove("is-spinning");
    }
  }

  async function jumpToActiveLiveRoute() {
    const active =
      state.routes.find((r) => r.live_bus_count > 0 && r.route_id !== state.routeId) ||
      state.routes.find((r) => r.live_bus_count > 0);
    if (!active) return;
    if (state.demoMode) setMode(false);
    state.activeScheduledId = null;
    state.hasFitBoundsForRoute = null;
    state.routeId = active.route_id;
    updateRoutePickerLabel();
    renderTripTabs();
    await selectRoute(active.route_id, null);
    showToast(`Switched to live Route ${active.route_short_name}`);
  }

  function startAutoRefresh() {
    if (state.autoPollTimer) clearInterval(state.autoPollTimer);
    state.autoPollTimer = setInterval(() => {
      if (!state.demoMode) {
        refreshEta();
        loadSchedule();
      }
    }, 15000);
  }

  // ------------------------------------------------------------------------
  // Utilities
  // ------------------------------------------------------------------------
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
