/**
 * app.js — SelfHealingCCP Live Observability Console Controller
 * Handles 5-second AWS telemetry polling, Apache ECharts CPU telemetry,
 * animated SVG dependency map updates, GSAP transitions, and confirmation-gated
 * failure simulations.
 */

const POLL_INTERVAL_MS = 5000;

const state = {
  chart: null,
  lastOverallStatus: null,
  currentFilter: "ALL",
  lastLogs: [],
  pendingSimMode: null,
  pollTimer: null,
  counters: {
    latency: 0,
    cpuCurrent: 0,
    cpuPeak: 0,
  },
};

const COLORS = {
  emerald: "#10B981",
  amber: "#F59E0B",
  crimson: "#EF4444",
  muted: "#71717A",
  grid: "#1D1D23",
  text: "#A1A1AA",
  bgCard: "#111114",
};

// ---------------------------------------------------------------------------
// Initialization
// ---------------------------------------------------------------------------
document.addEventListener("DOMContentLoaded", () => {
  if (window.lucide) {
    lucide.createIcons();
  }

  initChart();
  bindControls();
  animateInitialEntrance();

  // First immediate telemetry fetch, then 5s loop
  fetchStatus();
  startPollingCycle();
});

function animateInitialEntrance() {
  if (!window.gsap) return;
  gsap.from(".reveal-card", {
    y: 10,
    opacity: 0,
    duration: 0.38,
    stagger: 0.05,
    ease: "power2.out",
    clearProps: "transform,opacity",
  });
}

function pulseCardBorder(selector, colorHex) {
  if (!window.gsap) return;
  gsap.fromTo(
    selector,
    { borderColor: colorHex },
    { borderColor: "#222228", duration: 0.9, ease: "power2.out" }
  );
}

function animateCounter(el, key, targetValue, decimals = 0) {
  const safeTarget = Number.isFinite(targetValue) ? targetValue : 0;
  if (!window.gsap) {
    el.textContent = safeTarget.toFixed(decimals);
    state.counters[key] = safeTarget;
    return;
  }
  const obj = { val: state.counters[key] };
  gsap.to(obj, {
    val: safeTarget,
    duration: 0.4,
    ease: "power2.out",
    onUpdate: () => {
      el.textContent = obj.val.toFixed(decimals);
    },
    onComplete: () => {
      state.counters[key] = safeTarget;
    },
  });
}

// ---------------------------------------------------------------------------
// Polling & Progress Bar
// ---------------------------------------------------------------------------
function startPollingCycle() {
  resetProgressBar();
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(() => {
    fetchStatus();
    resetProgressBar();
  }, POLL_INTERVAL_MS);
}

function resetProgressBar() {
  const bar = document.getElementById("poll-progress-bar");
  if (!bar) return;
  if (window.gsap) {
    gsap.killTweensOf(bar);
    gsap.fromTo(
      bar,
      { width: "0%" },
      { width: "100%", duration: POLL_INTERVAL_MS / 1000, ease: "none" }
    );
  }
}

async function fetchStatus() {
  const refreshBtn = document.getElementById("btn-manual-refresh");
  const pollDot = document.getElementById("poll-dot");
  refreshBtn?.classList.add("spinning");

  try {
    const resp = await fetch("/api/status", { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }

    pollDot?.classList.remove("error");
    renderTelemetry(data);
  } catch (err) {
    pollDot?.classList.add("error");
    showBanner(`Telemetry fetch failed: ${err.message}`, "error");
  } finally {
    refreshBtn?.classList.remove("spinning");
  }
}

// ---------------------------------------------------------------------------
// Telemetry Rendering
// ---------------------------------------------------------------------------
function renderTelemetry(data) {
  // Topbar metadata
  document.getElementById("top-region").textContent = data.region;
  document.getElementById("top-instance-id").textContent = data.ec2.instance_id;
  document.getElementById("last-updated").textContent = formatUtcTime(data.timestamp);

  // KPI 1: Overall System Status
  const pill = document.getElementById("overall-status-pill");
  const statusText = document.getElementById("overall-status-text");
  const summaryEl = document.getElementById("overall-status-summary");

  const statusKey = data.overall_status.toLowerCase(); // healthy | warning | recovering | failed
  pill.className = `status-pill status-${statusKey}`;
  statusText.textContent = data.overall_status;
  summaryEl.textContent = data.status_summary;

  if (state.lastOverallStatus && state.lastOverallStatus !== data.overall_status) {
    const color =
      statusKey === "healthy"
        ? COLORS.emerald
        : statusKey === "failed"
          ? COLORS.crimson
          : COLORS.amber;
    pulseCardBorder("#card-overall-status", color);
  }
  state.lastOverallStatus = data.overall_status;

  // KPI 2: EC2 Compute Node
  const ec2StateEl = document.getElementById("ec2-state-text");
  ec2StateEl.textContent = data.ec2.state;
  ec2StateEl.style.color =
    data.ec2.state === "running"
      ? COLORS.emerald
      : data.ec2.state === "pending"
        ? COLORS.amber
        : COLORS.crimson;
  document.getElementById("ec2-type-text").textContent = data.ec2.instance_type;
  document.getElementById("ec2-id-text").textContent = data.ec2.instance_id;
  document.getElementById("ec2-ip-text").textContent = data.ec2.public_ip;

  // KPI 3: HTTP /health Probe
  const healthStatusEl = document.getElementById("health-status-text");
  const latencyEl = document.getElementById("health-latency-num");
  const urlEl = document.getElementById("health-url-text");

  if (data.health_check.reachable) {
    healthStatusEl.textContent = `${data.health_check.status_code} OK`;
    healthStatusEl.style.color = COLORS.emerald;
    animateCounter(latencyEl, "latency", data.health_check.latency_ms, 0);
  } else {
    healthStatusEl.textContent =
      data.ec2.state === "pending" || data.ec2.state === "running" ? "BOOTING" : "DOWN";
    healthStatusEl.style.color =
      data.ec2.state === "pending" || data.ec2.state === "running"
        ? COLORS.amber
        : COLORS.crimson;
    animateCounter(latencyEl, "latency", 0, 0);
  }
  urlEl.textContent = data.health_check.url || "No public IP assigned";

  // KPI 4: CloudWatch Alarms
  document.getElementById("alarms-active-count").textContent =
    `${data.active_alarms_count} / ${data.total_alarms_count}`;

  const warnAlarm = data.alarms.find((a) => a.role === "warning");
  const critAlarm = data.alarms.find((a) => a.role === "critical");
  renderAlarmChip("chip-alarm-warning", "WARN", warnAlarm, true);
  renderAlarmChip("chip-alarm-critical", "CRIT", critAlarm, false);

  // CPU Readouts & ECharts
  const latestCpu = data.cpu.latest ?? 0;
  const peakCpu = data.cpu.peak ?? 0;
  animateCounter(document.getElementById("cpu-current-num"), "cpuCurrent", latestCpu, 1);
  animateCounter(document.getElementById("cpu-peak-num"), "cpuPeak", peakCpu, 1);
  updateChart(data.cpu.datapoints, latestCpu);

  // Dependency Map
  renderDependencyMap(data.dependency_map, data.overall_status);

  // Footer resource metadata
  document.getElementById("meta-lambda-name").textContent = data.resources.lambda_name;
  document.getElementById("meta-sns-topic").textContent = data.resources.sns_topic;
  document.getElementById("meta-sns-email").textContent = data.resources.sns_email;

  // Incident logs
  state.lastLogs = data.incident_logs || [];
  renderIncidentLogs();

  // Disable critical button while simulation is running
  const critBtn = document.getElementById("btn-sim-critical");
  if (critBtn) {
    critBtn.disabled = Boolean(data.simulation?.in_progress);
    const labelSpan = critBtn.querySelector("span");
    if (labelSpan) {
      labelSpan.textContent = data.simulation?.in_progress
        ? "Simulation Running..."
        : "Trigger Critical Failure Demo";
    }
  }
}

function renderAlarmChip(elId, prefix, alarm, isWarning) {
  const el = document.getElementById(elId);
  if (!el || !alarm) return;
  el.textContent = `${prefix}: ${alarm.state}`;
  el.className = "alarm-chip";
  if (alarm.state === "OK") {
    el.classList.add("ok");
  } else if (alarm.state === "ALARM") {
    el.classList.add(isWarning ? "warn-alarm" : "alarm");
  }
}

// ---------------------------------------------------------------------------
// Apache ECharts CPU Utilization Telemetry Chart
// ---------------------------------------------------------------------------
function initChart() {
  const el = document.getElementById("cpu-chart");
  if (!el || !window.echarts) return;

  state.chart = echarts.init(el, null, { renderer: "canvas" });
  state.chart.setOption(buildChartOption([], 0));

  window.addEventListener("resize", () => {
    state.chart?.resize();
  });
}

function buildChartOption(datapoints, latestCpu) {
  const labels = datapoints.length ? datapoints.map((d) => d.label) : ["No data yet"];
  const values = datapoints.length ? datapoints.map((d) => d.average) : [0];

  const lineColor =
    latestCpu >= 90
      ? COLORS.crimson
      : latestCpu >= 75
        ? COLORS.amber
        : COLORS.emerald;

  return {
    animationDuration: 350,
    grid: {
      top: 18,
      right: 18,
      bottom: 26,
      left: 42,
    },
    tooltip: {
      trigger: "axis",
      backgroundColor: "#16161B",
      borderColor: "#2E2E36",
      borderWidth: 1,
      textStyle: {
        color: "#F4F4F5",
        fontFamily: "JetBrains Mono, monospace",
        fontSize: 12,
      },
      axisPointer: {
        type: "cross",
        lineStyle: { color: "#3F3F4A", width: 1, type: "dashed" },
        crossStyle: { color: "#3F3F4A", width: 1, type: "dashed" },
        label: {
          backgroundColor: "#222228",
          color: "#F4F4F5",
          fontFamily: "JetBrains Mono, monospace",
          fontSize: 11,
        },
      },
      formatter: (params) => {
        if (!params || !params.length) return "";
        const pt = params[0];
        return `${pt.axisValue} UTC<br/>CPU Avg: <strong>${Number(pt.value).toFixed(2)}%</strong>`;
      },
    },
    xAxis: {
      type: "category",
      boundaryGap: false,
      data: labels,
      axisLine: { lineStyle: { color: "#222228" } },
      axisTick: { show: false },
      axisLabel: {
        color: "#71717A",
        fontFamily: "JetBrains Mono, monospace",
        fontSize: 11,
      },
    },
    yAxis: {
      type: "value",
      min: 0,
      max: 100,
      interval: 25,
      splitLine: { lineStyle: { color: "#1A1A20", width: 1 } },
      axisLabel: {
        color: "#71717A",
        fontFamily: "JetBrains Mono, monospace",
        fontSize: 11,
        formatter: "{value}%",
      },
    },
    series: [
      {
        name: "CPU Utilization",
        type: "line",
        smooth: 0.2,
        showSymbol: datapoints.length <= 12,
        symbolSize: 5,
        itemStyle: { color: lineColor },
        lineStyle: { color: lineColor, width: 2 },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: hexToRgba(lineColor, 0.22) },
            { offset: 1, color: hexToRgba(lineColor, 0.01) },
          ]),
        },
        data: values,
        markLine: {
          silent: true,
          symbol: ["none", "none"],
          label: {
            position: "insideEndTop",
            fontFamily: "JetBrains Mono, monospace",
            fontSize: 10,
          },
          data: [
            {
              yAxis: 75,
              lineStyle: { color: COLORS.amber, type: "dashed", width: 1.2 },
              label: { formatter: "WARN 75%", color: COLORS.amber },
            },
            {
              yAxis: 90,
              lineStyle: { color: COLORS.crimson, type: "dashed", width: 1.2 },
              label: { formatter: "CRIT 90%", color: COLORS.crimson },
            },
          ],
        },
      },
    ],
  };
}

function updateChart(datapoints, latestCpu) {
  if (!state.chart) return;
  state.chart.setOption(buildChartOption(datapoints, latestCpu), true);
}

// ---------------------------------------------------------------------------
// Animated SVG Failure Dependency Map
// ---------------------------------------------------------------------------
function renderDependencyMap(depMap, overallStatus) {
  if (!depMap) return;

  const chip = document.getElementById("dep-overall-chip");
  chip.textContent = overallStatus.toUpperCase();
  chip.style.color = statusToColor(overallStatus);
  chip.style.borderColor = hexToRgba(statusToColor(overallStatus), 0.35);

  // Root node
  applySvgNodeState("ec2", depMap.root.status, depMap.root.detail, "svg-ec2-detail", "svg-ec2-status");

  // Children & edges
  const childMapping = {
    http_health: { edge: "edge-http", detailId: "svg-http-detail", statusId: "svg-http-status" },
    app_api: { edge: "edge-api", detailId: "svg-api-detail", statusId: "svg-api-status" },
    local_storage: { edge: "edge-storage", detailId: "svg-storage-detail", statusId: "svg-storage-status" },
  };

  for (const child of depMap.children) {
    const map = childMapping[child.id];
    if (!map) continue;
    applySvgNodeState(child.id, child.status, child.detail, map.detailId, map.statusId);

    const edgeEl = document.getElementById(map.edge);
    if (edgeEl) {
      const cls = child.status.toLowerCase(); // healthy | degraded | recovering | impacted
      edgeEl.setAttribute("class", `dep-edge edge-${cls}`);
    }
  }
}

function applySvgNodeState(nodeKey, status, detail, detailElId, statusElId) {
  const color = statusToColor(status);
  const dot = document.getElementById(`dot-${nodeKey}`);
  const accent = document.getElementById(`accent-${nodeKey}`);
  const detailEl = document.getElementById(detailElId);
  const statusEl = document.getElementById(statusElId);

  if (dot) dot.setAttribute("fill", color);
  if (accent) accent.setAttribute("fill", color);
  if (detailEl) detailEl.textContent = truncate(detail, 26);
  if (statusEl) {
    statusEl.textContent = status;
    statusEl.setAttribute("fill", color);
  }
}

function statusToColor(status) {
  const s = (status || "").toLowerCase();
  if (s === "healthy") return COLORS.emerald;
  if (s === "warning" || s === "degraded" || s === "recovering") return COLORS.amber;
  if (s === "failed" || s === "impacted") return COLORS.crimson;
  return COLORS.muted;
}

// ---------------------------------------------------------------------------
// Incident & Recovery History Table
// ---------------------------------------------------------------------------
function renderIncidentLogs() {
  const tbody = document.getElementById("incident-log-body");
  if (!tbody) return;

  const filtered = state.lastLogs.filter((entry) => {
    if (state.currentFilter === "ALL") return true;
    if (state.currentFilter === "RECOVERY") {
      return ["RECOVERY", "ALARM", "NOTIFICATION"].includes(entry.event_type);
    }
    if (state.currentFilter === "SIMULATION") {
      return ["SIMULATION", "WARNING", "CRITICAL"].includes(entry.event_type);
    }
    return true;
  });

  if (!filtered.length) {
    tbody.innerHTML =
      '<tr><td colspan="5" class="empty-cell">No matching incident or recovery events recorded yet.</td></tr>';
    return;
  }

  tbody.innerHTML = filtered
    .map((item) => {
      const badgeClass = eventBadgeClass(item.event_type);
      return `
        <tr>
          <td class="mono muted-xs">${escapeHtml(formatUtcFull(item.timestamp))}</td>
          <td><span class="badge ${badgeClass} mono">${escapeHtml(item.event_type)}</span></td>
          <td class="mono muted-xs">${escapeHtml(item.source)}</td>
          <td>${escapeHtml(item.action)}</td>
          <td class="mono muted-xs col-right">${escapeHtml(item.duration || "—")}</td>
        </tr>
      `;
    })
    .join("");
}

function eventBadgeClass(type) {
  switch (type) {
    case "RECOVERY":
    case "NOTIFICATION":
      return "badge-emerald";
    case "WARNING":
    case "SIMULATION":
      return "badge-amber";
    case "CRITICAL":
    case "ALARM":
    case "ERROR":
      return "badge-crimson";
    default:
      return "badge-neutral";
  }
}

// ---------------------------------------------------------------------------
// Controls & Confirmation Modal
// ---------------------------------------------------------------------------
function bindControls() {
  document.getElementById("btn-manual-refresh")?.addEventListener("click", () => {
    fetchStatus();
    startPollingCycle();
  });

  document.getElementById("btn-dismiss-banner")?.addEventListener("click", () => {
    document.getElementById("feedback-banner")?.classList.add("hidden");
  });

  document.querySelectorAll(".filter-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".filter-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.currentFilter = btn.dataset.filter;
      renderIncidentLogs();
    });
  });

  document.getElementById("btn-sim-critical")?.addEventListener("click", () => {
    openConfirmModal("critical");
  });

  document.getElementById("btn-sim-warning")?.addEventListener("click", () => {
    openConfirmModal("warning");
  });

  document.getElementById("btn-modal-close")?.addEventListener("click", closeConfirmModal);
  document.getElementById("btn-modal-cancel")?.addEventListener("click", closeConfirmModal);
  document.getElementById("btn-modal-confirm")?.addEventListener("click", executeSimulation);

  document.getElementById("confirm-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "confirm-modal") closeConfirmModal();
  });
}

function openConfirmModal(mode) {
  state.pendingSimMode = mode;
  const modal = document.getElementById("confirm-modal");
  const titleEl = document.getElementById("modal-title");
  const descEl = document.getElementById("modal-description");
  const detailsEl = document.getElementById("modal-details");

  if (mode === "critical") {
    titleEl.textContent = "Confirm Critical Failure Live Demo";
    descEl.textContent =
      "This will execute a real AWS outage and autonomous recovery sequence on your deployed Free Tier infrastructure:";
    detailsEl.textContent =
      "1. Call ec2:StopInstances on target EC2 node\n" +
      "2. Wait until EC2 reaches 'stopped' state (~15-25s)\n" +
      "3. Set SelfHealing-Critical-Failure alarm to ALARM\n" +
      "4. CloudWatch triggers SNS email + ec2-self-healer Lambda\n" +
      "5. Lambda starts EC2 and sends recovery confirmation email";
  } else {
    titleEl.textContent = "Confirm Predictive Warning Test";
    descEl.textContent =
      "This will trigger the predictive warning alarm without stopping or rebooting your EC2 instance:";
    detailsEl.textContent =
      "1. Set SelfHealing-Warning-HighCPU alarm to ALARM\n" +
      "2. CloudWatch publishes warning alert to SelfHealingAlerts SNS\n" +
      "3. EC2 compute node and /health endpoint remain online";
  }

  modal.classList.remove("hidden");
  if (window.gsap) {
    gsap.fromTo(
      ".modal-card",
      { y: 8, opacity: 0 },
      { y: 0, opacity: 1, duration: 0.25, ease: "power2.out" }
    );
  }
}

function closeConfirmModal() {
  state.pendingSimMode = null;
  document.getElementById("confirm-modal")?.classList.add("hidden");
}

async function executeSimulation() {
  const mode = state.pendingSimMode;
  if (!mode) return;

  const confirmBtn = document.getElementById("btn-modal-confirm");
  confirmBtn.disabled = true;
  confirmBtn.textContent = "Executing...";

  try {
    const resp = await fetch("/api/simulate-failure", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode, confirm: true }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }

    closeConfirmModal();
    showBanner(data.message, mode === "critical" ? "warning" : "success");
    fetchStatus();
  } catch (err) {
    closeConfirmModal();
    showBanner(`Simulation failed: ${err.message}`, "error");
  } finally {
    confirmBtn.disabled = false;
    confirmBtn.textContent = "Confirm & Execute";
  }
}

function showBanner(message, variant = "success") {
  const banner = document.getElementById("feedback-banner");
  const textEl = document.getElementById("feedback-text");
  if (!banner || !textEl) return;

  banner.className = `banner banner-${variant}`;
  textEl.textContent = message;
  banner.classList.remove("hidden");
}

// ---------------------------------------------------------------------------
// Formatting Utilities
// ---------------------------------------------------------------------------
function formatUtcTime(iso) {
  if (!iso) return "--:--:-- UTC";
  const d = new Date(iso);
  return `${d.toISOString().slice(11, 19)} UTC`;
}

function formatUtcFull(iso) {
  if (!iso) return "--";
  const d = new Date(iso);
  return d.toISOString().replace("T", " ").slice(0, 19);
}

function truncate(str, maxLen) {
  if (!str) return "";
  return str.length > maxLen ? `${str.slice(0, maxLen - 1)}…` : str;
}

function hexToRgba(hex, alpha) {
  const clean = hex.replace("#", "");
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
