/* PowerAble — dashboard behaviour.
   Handles:
   - Local clock display
   - Relay ON/OFF controls for 3 sockets (waits for hardware acknowledgment)
   - Validated All ON / All OFF bulk controls
   - Authenticated SSE command-state updates with snapshot polling fallback
   - Connectivity expiry refresh without requiring a new MQTT message
   - Live status polling with delayed-response protection
   - Real-time energy readings display per socket
   - Estimated electricity cost calculation */

(function () {
  "use strict";

  var API_BASE = "/api";
  var POLL_INTERVAL = 15000; // 15 seconds for device status
  var ENERGY_POLL_INTERVAL = 5000; // 5 seconds for energy readings
  var DEFAULT_TELEMETRY_FRESHNESS_SECONDS = 45;
  var DEFAULT_TELEMETRY_GRACE_SECONDS = 15;
  var ACK_TIMEOUT_SECONDS = 30; // Max time to wait for acknowledgment
  var SNAPSHOT_POLL_INTERVAL = 500; // HTTPS fallback when SSE is unavailable
  var EXPIRY_CHECK_INTERVAL = 1000; // Recheck connectivity deadlines locally
  var csrfToken = document.querySelector('meta[name="csrf-token"]');

  var pageRoot = document.querySelector("[data-dashboard-revision]");
  var pageRevision = readNumberAttribute(pageRoot, "data-dashboard-revision", 0);
  var heartbeatTimeoutSeconds = readNumberAttribute(
    pageRoot,
    "data-heartbeat-timeout-seconds",
    60
  );
  var hardwareFreshnessSeconds = readNumberAttribute(
    pageRoot,
    "data-hardware-freshness-seconds",
    60
  );
  var lifecycleRoot = document.querySelector("[data-telemetry-freshness-seconds]");
  var telemetryFreshnessSeconds = readNumberAttribute(
    lifecycleRoot,
    "data-telemetry-freshness-seconds",
    DEFAULT_TELEMETRY_FRESHNESS_SECONDS
  );
  var telemetryGraceSeconds = readNumberAttribute(
    lifecycleRoot,
    "data-telemetry-grace-seconds",
    DEFAULT_TELEMETRY_GRACE_SECONDS
  );
  var electricityRate = readFloatAttribute(
    lifecycleRoot,
    "data-electricity-rate",
    14
  );

  // Last accepted server state per device. Every asynchronous response carries
  // a server revision; older responses are discarded rather than repainting
  // newer connectivity, relay, or command information.
  var deviceState = {};
  var telemetryState = {};
  var deviceRevision = {};
  var expiryHandled = {};
  var pendingCommands = {};
  var terminalCommands = {};
  var commandRequestStartedAt = {};
  var snapshotFallbackTimer = null;

  function monotonicNow() {
    return window.performance && typeof window.performance.now === "function"
      ? window.performance.now()
      : Date.now();
  }

  function logBrowserLatency(stage, commandId, durationMs) {
    if (!window.console || typeof window.console.info !== "function") return;
    window.console.info(
      JSON.stringify({
        event: "powerable_latency",
        stage: stage,
        command_id: commandId,
        duration_ms: Math.round(durationMs * 1000) / 1000,
      })
    );
  }

  function logDashboardUpdateLatency(commandId) {
    if (
      !commandId ||
      typeof commandRequestStartedAt[commandId] !== "number"
    ) {
      return;
    }
    logBrowserLatency(
      "browser_dashboard_update",
      commandId,
      monotonicNow() - commandRequestStartedAt[commandId]
    );
    delete commandRequestStartedAt[commandId];
  }

  function readNumberAttribute(element, name, fallback) {
    if (!element || typeof element.getAttribute !== "function") return fallback;
    var raw = element.getAttribute(name);
    var value = parseInt(raw, 10);
    return isNaN(value) ? fallback : value;
  }

  function readFloatAttribute(element, name, fallback) {
    if (!element || typeof element.getAttribute !== "function") return fallback;
    var value = parseFloat(element.getAttribute(name));
    return isNaN(value) ? fallback : value;
  }

  function getCsrfToken() {
    if (csrfToken) return csrfToken.getAttribute("content");
    // Fallback: try to get from hidden form field
    var field = document.querySelector('input[name="csrf_token"]');
    return field ? field.value : "";
  }

  function allCards() {
    return document.querySelectorAll("[data-device-id]");
  }

  function findCard(deviceId) {
    var cards = allCards();
    for (var i = 0; i < cards.length; i += 1) {
      if (cards[i].getAttribute("data-device-id") === deviceId) return cards[i];
    }
    return null;
  }

  function parseDate(value) {
    if (!value || typeof value !== "string") return null;
    var text = value.trim();
    if (!text) return null;
    // Older templates emit naive UTC timestamps; treat them as UTC.
    if (/^\d{4}-\d{2}-\d{2}T/.test(text) && !/(Z|z|[+-]\d{2}:\d{2})$/.test(text)) {
      text += "Z";
    }
    var parsed = Date.parse(text);
    return isNaN(parsed) ? null : parsed;
  }

  function responseRevision(payload, envelopeRevision, generatedAt) {
    if (payload && typeof payload.revision === "number") return payload.revision;
    if (typeof envelopeRevision === "number") return envelopeRevision;
    var generated = parseDate(generatedAt);
    if (generated !== null) return generated * 1000;
    return Math.floor(Date.now() * 1000);
  }

  function acceptRevision(deviceId, revision) {
    if (!deviceId || typeof revision !== "number") return false;
    var current = deviceRevision[deviceId];
    if (typeof current !== "number") current = pageRevision || 0;
    if (revision <= current) return false; // delayed or duplicate response
    deviceRevision[deviceId] = revision;
    return true;
  }

  function fetchJson(url, options) {
    var config = options || {};
    config.cache = "no-store";
    return fetch(url, config).then(function (response) {
      return response.json().then(function (data) {
        return { ok: response.ok, data: data };
      });
    });
  }

  // ---- Local clock ----

  var clock = document.querySelector("[data-local-clock]");

  function updateClock() {
    if (!clock) return;
    clock.textContent = new Date().toLocaleTimeString([], {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  updateClock();
  if (clock) {
    window.setInterval(updateClock, 1000);
  }

  // ---- Shared connectivity / relay helpers ----

  function relayControlAllowed(device) {
    if (device && typeof device.relay_control_allowed === "boolean") {
      return device.relay_control_allowed;
    }
    return !!(device && device.online);
  }

  function relayControlReason(device) {
    if (device && device.relay_control_reason_label) {
      return device.relay_control_reason_label;
    }
    return "Outlet is offline";
  }

  function legacyDeviceFromCard(card) {
    return {
      online: card.getAttribute("data-online") === "1",
      relay_control_allowed: card.getAttribute("data-relay-control-allowed") === "1",
      relay_control_reason_label:
        card.getAttribute("data-relay-control-reason") || "Relay controls unavailable",
      sockets: {},
    };
  }

  function isTerminalStatus(status) {
    return (
      status === "completed" ||
      status === "confirmed" ||
      status === "failed" ||
      status === "expired"
    );
  }

  function getReportedState(card, socketNumber) {
    var deviceId = card.getAttribute("data-device-id");
    var device = deviceState[deviceId];
    if (device && device.sockets && device.sockets[socketNumber]) {
      var reported = device.sockets[socketNumber].relay_state;
      if (reported === "on" || reported === "off") return reported;
    }
    var stateEl = card.querySelector(
      '[data-relay-state-socket="' + socketNumber + '"]'
    );
    var text = stateEl ? stateEl.textContent.trim().toUpperCase() : "";
    if (text === "ON" || text === "OFF") return text.toLowerCase();
    return "unknown";
  }

  function hasPendingCommand(card, socketNumber) {
    var deviceId = card.getAttribute("data-device-id");
    var pending = pendingCommands[deviceId];
    return !!(pending && pending[socketNumber]);
  }

  function setPendingCommand(card, socketNumber, commandId) {
    var deviceId = card.getAttribute("data-device-id");
    if (!pendingCommands[deviceId]) pendingCommands[deviceId] = {};
    pendingCommands[deviceId][socketNumber] = commandId || "pending";
  }

  function clearPendingCommand(card, socketNumber, commandId) {
    var deviceId = card.getAttribute("data-device-id");
    var pending = pendingCommands[deviceId];
    if (!pending || !pending[socketNumber]) return;
    if (
      commandId &&
      pending[socketNumber] !== commandId &&
      pending[socketNumber] !== "pending"
    ) {
      return;
    }
    delete pending[socketNumber];
  }

  function setTokenClass(element, token) {
    if (!element) return;
    var classes = (element.getAttribute("class") || "")
      .replace(/\bis-(online|waiting|offline)\b/g, "")
      .replace(/\s+/g, " ")
      .trim();
    element.className = classes ? classes + " is-" + token : "is-" + token;
  }

  // ---- Rendering (one path for initial state, SSE, and polling) ----

  function renderSocketState(card, socketNumber, reportedState) {
    var stateEl = card.querySelector(
      '[data-relay-state-socket="' + socketNumber + '"]'
    );
    var button = card.querySelector(
      '[data-relay-toggle][data-socket="' + socketNumber + '"]'
    );
    var pending = hasPendingCommand(card, socketNumber);
    var state = (reportedState || "unknown").toLowerCase();
    var display = pending ? "waiting" : state;

    if (stateEl) {
      stateEl.textContent = pending ? "WAITING" : display.toUpperCase();
      stateEl.className = "relay-state is-" + (pending ? "unknown" : display);
      stateEl.style.fontStyle = pending ? "italic" : "";
    }
    if (button) {
      if (pending) {
        button.textContent = "...";
      } else {
        button.textContent = state === "on" ? "OFF" : "ON";
      }
      button.className =
        "btn btn-sm btn-relay " +
        (state === "on" ? "btn-relay-on" : "btn-relay-off");
    }
  }

  function renderRelayButtons(card, device) {
    var allowed = relayControlAllowed(device);
    var reason = relayControlReason(device);
    card.setAttribute("data-relay-control-allowed", allowed ? "1" : "0");
    card.setAttribute("data-relay-control-reason", reason);

    var buttons = card.querySelectorAll("[data-relay-toggle]");
    for (var i = 0; i < buttons.length; i += 1) {
      var button = buttons[i];
      var socketNumber = parseInt(button.getAttribute("data-socket"), 10);
      var pending = hasPendingCommand(card, socketNumber);
      button.disabled = !allowed || pending;
      if (pending) {
        button.title = "Waiting for hardware confirmation";
      } else if (!allowed) {
        button.title = reason;
      } else {
        button.title = "Relay control available";
      }
    }
  }

  function updateConnectivityDisplay(card, device) {
    var hardwareEl = card.querySelector("[data-hardware-display]");
    if (hardwareEl && typeof device.hardware_label === "string") {
      var dot = hardwareEl.querySelector(".dot");
      if (!dot) {
        dot = document.createElement("span");
        dot.className = "dot";
      }
      var tone = device.hardware_tone || (device.hardware_status || "unknown").toLowerCase();
      dot.className = "dot is-" + tone;
      hardwareEl.textContent = "";
      hardwareEl.appendChild(dot);
      hardwareEl.appendChild(document.createTextNode(" " + device.hardware_label));
    }

    var networkEl = card.querySelector("[data-network-display]");
    if (networkEl && typeof device.network_mode_label === "string") {
      networkEl.textContent = device.network_mode_label;
    }

    var connectionEl = card.querySelector("[data-connection-display]");
    if (connectionEl && typeof device.connection_type_label === "string") {
      connectionEl.textContent = device.connection_type_label;
    }

    var lastEl = card.querySelector("[data-last-communication]");
    if (lastEl && typeof device.last_seen_label === "string") {
      lastEl.textContent = device.last_seen_label;
    }
  }

  function updateConnectionUI(card, device) {
    var dot = card.querySelector(".monitor-foot .dot");
    setTokenClass(dot, device.connection_tone || device.connection_status || "waiting");

    var label = card.querySelector(".monitor-foot");
    if (label && typeof device.connection_label === "string") {
      if (label.lastChild) {
        label.lastChild.textContent = " " + device.connection_label;
      } else {
        label.appendChild(document.createTextNode(" " + device.connection_label));
      }
    }
  }

  function updateSummaryFromCards() {
    var reporting = 0;
    var total = 0;
    var cards = allCards();
    for (var i = 0; i < cards.length; i += 1) {
      total += 1;
      var deviceId = cards[i].getAttribute("data-device-id");
      var device = deviceState[deviceId];
      if (device && typeof device.online === "boolean") {
        if (device.online) reporting += 1;
      } else if (cards[i].getAttribute("data-online") === "1") {
        reporting += 1;
      }
    }

    var message = reporting > 0 ? "Receiving data" : "Waiting for data";
    var statusText = document.querySelector("[data-dashboard-status-text]");
    var metaText = document.querySelector("[data-dashboard-meta-text]");
    var reportingCount = document.querySelector("[data-dashboard-reporting]");
    if (statusText) statusText.textContent = message;
    if (metaText) metaText.textContent = message;
    if (reportingCount) reportingCount.textContent = String(reporting);
    setTokenClass(document.querySelector("[data-dashboard-status-pill]"), reporting > 0 ? "online" : "waiting");
    setTokenClass(document.querySelector("[data-dashboard-status-dot]"), reporting > 0 ? "online" : "waiting");
    setTokenClass(document.querySelector("[data-dashboard-meta-dot]"), reporting > 0 ? "online" : "waiting");
    return { reporting: reporting, total: total };
  }

  function updateBulkButtons() {
    var buttons = document.querySelectorAll("[data-bulk-relay]");
    if (!buttons.length) return;

    var busy = false;
    for (var i = 0; i < buttons.length; i += 1) {
      if (buttons[i].textContent.trim() === "...") busy = true;
    }

    var eligible = false;
    var cards = allCards();
    for (var j = 0; j < cards.length; j += 1) {
      if (cards[j].getAttribute("data-relay-control-allowed") === "1") {
        eligible = true;
        break;
      }
    }

    var title = eligible
      ? "Turn all eligible sockets ON/OFF"
      : "No outlets currently allow relay control";
    for (var k = 0; k < buttons.length; k += 1) {
      buttons[k].disabled = busy || !eligible;
      buttons[k].title = title;
    }
  }

  function renderDevice(card, device) {
    if (!card || !device) return;
    var deviceId = card.getAttribute("data-device-id");
    deviceState[deviceId] = device;

    var sockets = device.sockets || {};
    Object.keys(sockets).forEach(function (socketNumber) {
      renderSocketState(
        card,
        parseInt(socketNumber, 10),
        sockets[socketNumber].relay_state || "unknown"
      );
    });

    renderRelayButtons(card, device);
    updateConnectivityDisplay(card, device);
    updateConnectionUI(card, device);
    if (device.telemetry && device.telemetry.sockets) {
      telemetryState[deviceId] = device.telemetry;
      renderTelemetry(card, device, device.telemetry);
    }
    updateSummaryFromCards();
    updateBulkButtons();
  }

  function renderFromStored(card) {
    var deviceId = card.getAttribute("data-device-id");
    renderDevice(card, deviceState[deviceId] || legacyDeviceFromCard(card));
  }

  function applyCommandViews(card, device) {
    var latest = device.latest_commands || {};
    Object.keys(latest).forEach(function (socketNumber) {
      var view = latest[socketNumber];
      if (!view) return;
      var socket = parseInt(socketNumber, 10);
      if (isNaN(socket)) return;

      setCommandStatus(card, socket, view.display_status, view.command_id);
      if (view.command_id && isTerminalStatus(view.display_status)) {
        terminalCommands[view.command_id] = true;
        clearPendingCommand(card, socket, view.command_id);
        logDashboardUpdateLatency(view.command_id);
      }
    });
  }

  function isExpiredForDevice(card, device) {
    var now = Date.now();
    var networkDeadline = deadlineMs(card, device, "network");
    var hardwareDeadline = deadlineMs(card, device, "hardware");
    return (
      (networkDeadline !== null && now >= networkDeadline) ||
      (hardwareDeadline !== null && now >= hardwareDeadline)
    );
  }

  function applyDevicePayload(device, revision) {
    if (!device) return false;
    var deviceId = device.device_id;
    if (!deviceId) return false;
    var card = findCard(deviceId);
    if (!card) return false;
    if (!acceptRevision(deviceId, revision)) return false;
    var existingDevice = deviceState[deviceId];
    if (!device.telemetry && existingDevice && existingDevice.telemetry) {
      device.telemetry = existingDevice.telemetry;
    }

    applyCommandViews(card, device);
    // A payload that is already expired must not trigger a refresh loop.
    expiryHandled[deviceId] = isExpiredForDevice(card, device);
    renderDevice(card, device);
    return true;
  }

  function applySnapshot(snapshot) {
    if (!snapshot || !snapshot.ok || !snapshot.devices) return;
    if (typeof snapshot.heartbeat_timeout_seconds === "number") {
      heartbeatTimeoutSeconds = snapshot.heartbeat_timeout_seconds;
    }
    if (typeof snapshot.hardware_freshness_seconds === "number") {
      hardwareFreshnessSeconds = snapshot.hardware_freshness_seconds;
    }
    if (typeof snapshot.telemetry_freshness_seconds === "number") {
      telemetryFreshnessSeconds = snapshot.telemetry_freshness_seconds;
    }
    if (typeof snapshot.telemetry_initializing_grace_seconds === "number") {
      telemetryGraceSeconds = snapshot.telemetry_initializing_grace_seconds;
    }
    if (typeof snapshot.electricity_rate_php_kwh === "number") {
      electricityRate = snapshot.electricity_rate_php_kwh;
    }

    Object.keys(snapshot.devices).forEach(function (deviceId) {
      var device = snapshot.devices[deviceId];
      if (!device) return;
      if (!device.device_id) device.device_id = deviceId;
      applyDevicePayload(
        device,
        responseRevision(device, snapshot.revision, snapshot.generated_at)
      );
    });
    updateSummaryFromCards();
    updateBulkButtons();
  }

  function fetchSnapshot() {
    return fetchJson(API_BASE + "/dashboard/snapshot")
      .then(function (result) {
        if (result.ok && result.data && result.data.ok) {
          applySnapshot(result.data);
        }
        return result;
      })
      .catch(function () {
        return null;
      });
  }

  // ---- Command status / acknowledgment waiting ----

  function setCommandStatus(card, socketNumber, status, commandId) {
    var statusEl = card.querySelector(
      '[data-command-status-socket="' + socketNumber + '"]'
    );
    if (!statusEl) return;

    var labels = {
      pending: "Pending",
      published: "Published",
      acknowledged: "Acknowledged",
      completed: "Completed",
      failed: "Failed",
      expired: "Expired",
      offline: "Offline",
      idle: "",
    };
    // Accept older cached snapshots without collapsing new evidence.
    var normalized =
      status === "delivered"
        ? "published"
        : status === "confirmed"
          ? "completed"
          : status;
    var state = labels[normalized] ? normalized : "idle";
    statusEl.textContent = labels[state];
    statusEl.setAttribute("data-state", state);
    statusEl.title = commandId
      ? "Command " + commandId + " — " + (labels[state] || "no recent command")
      : labels[state] || "No recent command";
  }

  function pollForAcknowledgment(card, socketNumber, commandId) {
    window.setTimeout(function () {
      if (commandId && terminalCommands[commandId]) return;
      showNotification(
        "Socket " +
          socketNumber +
          " has no hardware confirmation yet. The command remains pending; check connectivity before retrying.",
        "warning"
      );
    }, ACK_TIMEOUT_SECONDS * 1000);
  }

  // ---- Relay control with acknowledgment waiting ----

  function handleRelayToggle(button) {
    if (!button || typeof button.getAttribute !== "function" || button.disabled) return;

    var card = button.closest ? button.closest("[data-device-id]") : null;
    if (!card || typeof card.getAttribute !== "function") return;

    var deviceId = card.getAttribute("data-device-id");
    var socketNumber = parseInt(button.getAttribute("data-socket"), 10);
    var currentState = getReportedState(card, socketNumber);
    var desiredState = currentState === "on" ? "off" : "on";
    var requestStartedAt = monotonicNow();

    setPendingCommand(card, socketNumber);
    renderSocketState(card, socketNumber, currentState);
    renderRelayButtons(card, deviceState[deviceId] || legacyDeviceFromCard(card));

    fetchJson(API_BASE + "/device/" + encodeURIComponent(deviceId) + "/relay", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": getCsrfToken(),
      },
      body: JSON.stringify({
        socket_number: socketNumber,
        desired_state: desiredState,
      }),
    })
      .then(function (result) {
        if (result.ok && result.data && result.data.ok) {
          var command = result.data.command || {};
          var commandId = command.command_id;
          if (commandId) {
            commandRequestStartedAt[commandId] = requestStartedAt;
            logBrowserLatency(
              "browser_request",
              commandId,
              monotonicNow() - requestStartedAt
            );
          }
          if (commandId && terminalCommands[commandId]) {
            clearPendingCommand(card, socketNumber, commandId);
            logDashboardUpdateLatency(commandId);
            renderFromStored(card);
            return;
          }
          if (commandId && isTerminalStatus(command.status)) {
            terminalCommands[commandId] = true;
            clearPendingCommand(card, socketNumber, commandId);
            logDashboardUpdateLatency(commandId);
            renderFromStored(card);
            return;
          }
          setPendingCommand(card, socketNumber, commandId);
          renderSocketState(card, socketNumber, getReportedState(card, socketNumber));
          renderRelayButtons(card, deviceState[deviceId] || legacyDeviceFromCard(card));
          showNotification(
            "Command sent for socket " + socketNumber + " — waiting for confirmation",
            "info"
          );
          pollForAcknowledgment(card, socketNumber, commandId);
        } else {
          clearPendingCommand(card, socketNumber);
          var message =
            (result.data && (result.data.message || result.data.error)) || "Command failed";
          showNotification(message, "error");
          renderFromStored(card);
        }
      })
      .catch(function (error) {
        clearPendingCommand(card, socketNumber);
        showNotification("Network error: " + error.message, "error");
        renderFromStored(card);
      });
  }

  function setBulkBusy(busy) {
    var buttons = document.querySelectorAll("[data-bulk-relay]");
    for (var i = 0; i < buttons.length; i += 1) {
      if (busy) {
        buttons[i].textContent = "...";
        buttons[i].disabled = true;
      }
    }
    if (!busy) {
      buttons = document.querySelectorAll("[data-bulk-relay]");
      for (var j = 0; j < buttons.length; j += 1) {
        buttons[j].textContent = buttons[j].getAttribute("data-bulk-relay") === "on"
          ? "All ON"
          : "All OFF";
      }
      updateBulkButtons();
    }
  }

  function handleBulkRelay(button) {
    if (button.disabled) return;
    var desiredState = button.getAttribute("data-bulk-relay");
    if (desiredState !== "on" && desiredState !== "off") return;

    setBulkBusy(true);
    fetchJson(API_BASE + "/dashboard/bulk-relay", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": getCsrfToken(),
      },
      body: JSON.stringify({ desired_state: desiredState }),
    })
      .then(function (result) {
        if (result.ok && result.data && result.data.ok) {
          var queued = result.data.queued || [];
          var skipped = result.data.skipped || [];
          showNotification(
            "Queued " +
              queued.length +
              " command(s); skipped " +
              skipped.length +
              ".",
            skipped.length ? "warning" : "success"
          );
          queued.forEach(function (item) {
            var card = findCard(item.device_id);
            if (!card) return;
            setPendingCommand(card, item.socket_number, item.command_id);
            renderSocketState(
              card,
              item.socket_number,
              getReportedState(card, item.socket_number)
            );
            renderRelayButtons(card, deviceState[item.device_id] || legacyDeviceFromCard(card));
            pollForAcknowledgment(card, item.socket_number, item.command_id);
          });
          fetchSnapshot();
        } else {
          var message =
            (result.data && (result.data.message || result.data.error)) ||
            "Bulk command failed";
          showNotification(message, "error");
        }
      })
      .catch(function (error) {
        showNotification("Network error: " + error.message, "error");
      })
      .then(function () {
        setBulkBusy(false);
      });
  }

  // ---- Status polling ----

  function pollDeviceStatus() {
    var cards = allCards();
    for (var i = 0; i < cards.length; i += 1) {
      (function (card) {
        var deviceId = card.getAttribute("data-device-id");
        fetchJson(API_BASE + "/devices/" + encodeURIComponent(deviceId))
          .then(function (result) {
            if (!result.ok || !result.data || !result.data.ok || !result.data.device) return;
            var device = result.data.device;
            if (!device.device_id) device.device_id = deviceId;
            applyDevicePayload(
              device,
              responseRevision(device, result.data.revision, result.data.generated_at)
            );
          })
          .catch(function () {
            // Silently fail on poll errors; SSE/expiry refresh remains active.
          });
      })(cards[i]);
    }
  }

  function startDashboardUpdates() {
    if (typeof window.EventSource === "function") {
      var source = new EventSource(API_BASE + "/dashboard/events");
      source.onopen = function () {
        if (snapshotFallbackTimer !== null) {
          window.clearInterval(snapshotFallbackTimer);
          snapshotFallbackTimer = null;
        }
      };
      source.addEventListener("snapshot", function (event) {
        if (snapshotFallbackTimer !== null) {
          window.clearInterval(snapshotFallbackTimer);
          snapshotFallbackTimer = null;
        }
        try {
          applySnapshot(JSON.parse(event.data));
        } catch (error) {
          // Ignore malformed events; HTTPS fallback remains available.
        }
      });
      source.onerror = function () {
        fetchSnapshot();
        if (snapshotFallbackTimer === null) {
          snapshotFallbackTimer = window.setInterval(
            fetchSnapshot,
            SNAPSHOT_POLL_INTERVAL
          );
        }
      };
    } else {
      fetchSnapshot();
      snapshotFallbackTimer = window.setInterval(
        fetchSnapshot,
        SNAPSHOT_POLL_INTERVAL
      );
    }
  }

  // ---- Connectivity expiry without waiting for MQTT traffic ----

  function deadlineMs(card, device, kind) {
    var deadlines = device.connectivity_deadlines || {};
    var fromPayload = parseDate(
      kind === "network"
        ? deadlines.network_expires_at
        : deadlines.hardware_expires_at
    );
    if (fromPayload !== null) return fromPayload;

    var raw = card.getAttribute(
      kind === "network" ? "data-last-seen-at" : "data-hardware-status-at"
    );
    var observed = parseDate(raw);
    if (observed === null) return null;
    var ttl = kind === "network" ? heartbeatTimeoutSeconds : hardwareFreshnessSeconds;
    return observed + ttl * 1000;
  }

  function deriveExpiredState(card, device) {
    var derived = {};
    Object.keys(device).forEach(function (key) {
      derived[key] = device[key];
    });

    var now = Date.now();
    var networkDeadline = deadlineMs(card, device, "network");
    var hardwareDeadline = deadlineMs(card, device, "hardware");
    var networkExpired = networkDeadline !== null && now >= networkDeadline;
    var hardwareExpired = hardwareDeadline !== null && now >= hardwareDeadline;

    if (networkExpired) {
      derived.online = false;
      derived.connection_status = device.last_seen_at ? "offline" : "unknown";
      derived.connection_label = "Offline";
      derived.connection_tone = "offline";
      derived.network_mode = "offline";
      derived.network_mode_label = "Offline";
      derived.relay_control_allowed = false;
      derived.relay_control_reason = "network_stale";
      derived.relay_control_reason_label = "Network data is stale";
    }

    if (hardwareExpired) {
      derived.hardware_status = "UNKNOWN";
      derived.hardware_label = "Unknown";
      derived.hardware_tone = "unknown";
      derived.hardware_status_fresh = false;
      if (!networkExpired) {
        derived.relay_control_allowed = false;
        derived.relay_control_reason = "hardware_stale";
        derived.relay_control_reason_label = "Hardware status is stale";
      }
    }

    return derived;
  }

  function checkConnectivityExpiry() {
    var needsServerRefresh = false;
    var cards = allCards();

    for (var i = 0; i < cards.length; i += 1) {
      var card = cards[i];
      var deviceId = card.getAttribute("data-device-id");
      var device = deviceState[deviceId] || legacyDeviceFromCard(card);
      var expired = isExpiredForDevice(card, device);

      if (expired && !expiryHandled[deviceId]) {
        expiryHandled[deviceId] = true;
        renderDevice(card, deriveExpiredState(card, device));
        needsServerRefresh = true;
      }
    }

    if (needsServerRefresh) fetchSnapshot();
  }

  // ---- Notifications ----

  function showNotification(message, type) {
    var notice = document.createElement("div");
    notice.className = "notice notice-" + (type === "success" ? "success" : (type === "info" ? "info" : "warning"));
    var bgColor = type === "success" ? "#d4edda" : (type === "info" ? "#d1ecf1" : "#fff3cd");
    var borderColor = type === "success" ? "#c3e6cb" : (type === "info" ? "#bee5eb" : "#ffeeba");
    var textColor = type === "success" ? "#155724" : (type === "info" ? "#0c5460" : "#856404");
    notice.style.cssText = "position:fixed;top:20px;right:20px;z-index:9999;padding:12px 20px;border-radius:8px;max-width:400px;box-shadow:0 4px 12px rgba(0,0,0,0.15);background:" + bgColor + ";border:1px solid " + borderColor + ";color:" + textColor + ";";
    notice.textContent = message;
    document.body.appendChild(notice);

    window.setTimeout(function () {
      notice.remove();
    }, 4000);
  }

  // ---- Event delegation ----

  document.addEventListener("click", function (event) {
    var target = event && event.target;
    if (!target || typeof target.closest !== "function") return;

    var bulkButton = target.closest("[data-bulk-relay]");
    if (bulkButton) {
      handleBulkRelay(bulkButton);
      return;
    }

    var button = target.closest("[data-relay-toggle]");
    if (button) {
      handleRelayToggle(button);
    }
  });

  // ---- Telemetry freshness / availability ----
  // This mirrors app/services/telemetry_service.py. The server supplies the
  // original observation time and relay transition anchor; the browser uses
  // the same deadlines locally so indicators expire without new MQTT traffic.

  var TELEMETRY_STATE_LABELS = {
    STANDBY: "Standby — relay is OFF",
    INITIALIZING: "Initializing — waiting for the first ON-cycle reading",
    ONLINE: "Live telemetry",
    STALE: "Stale — last measurement is too old",
    UNAVAILABLE: "Unavailable — no trusted device evidence",
    AWAITING_DATA: "Awaiting first verified reading",
  };

  var TELEMETRY_STATE_TITLES = {
    STANDBY: "Relay is OFF. Live electrical values are hidden.",
    INITIALIZING: "A fresh reading is required after the ON transition.",
    ONLINE: "Fresh PZEM-004T observation from the current ON cycle.",
    STALE: "The last observation is outside the freshness window.",
    UNAVAILABLE: "Network or hardware evidence is missing, stale, or disconnected.",
    AWAITING_DATA: "No authenticated measurement has been received for this socket.",
  };

  var TELEMETRY_LIVE_FIELDS = [
    "voltage",
    "current",
    "power_watts",
    "frequency",
    "power_factor",
  ];

  function telemetryUnavailable(device) {
    if (!device) return false; // A polling-only card keeps the server decision.
    if (device.online === false) return true;
    if (device.requires_explicit_hardware_status === true) {
      if (!device.hardware_status_fresh || device.hardware_connected !== true) {
        return true;
      }
    }
    return false;
  }

  function telemetryAgeLabel(seconds) {
    if (seconds === null) return "No measurement timestamp";
    var value = Math.max(0, Math.floor(seconds));
    if (value < 5) return "Measured just now";
    if (value < 60) return "Measured " + value + " s ago";
    if (value < 3600) return "Measured " + Math.floor(value / 60) + " min ago";
    return "Measured " + Math.floor(value / 3600) + " h ago";
  }

  function deriveTelemetryView(view, device) {
    if (!view) return null;
    var derived = {};
    Object.keys(view).forEach(function (key) {
      derived[key] = view[key];
    });

    var now = Date.now();
    var recorded = parseDate(view.effective_recorded_at || view.recorded_at);
    var transition = parseDate(view.relay_transition_at);
    var observationTrusted = view.observation_trusted !== false;
    var ageSeconds = recorded === null ? null : Math.max(0, (now - recorded) / 1000);
    // Never promote a server-side UNAVAILABLE decision to live merely because
    // the energy poll arrived before the device connectivity poll.
    var unavailable = telemetryUnavailable(device) || view.state === "UNAVAILABLE";
    var state;

    if (unavailable) {
      state = "UNAVAILABLE";
    } else if (view.relay_state === "off") {
      state = "STANDBY";
    } else if (view.relay_state !== "on") {
      state = "UNAVAILABLE";
    } else if (observationTrusted === false) {
      // A timestamp-less legacy sample cannot prove the current ON cycle.
      state = "STALE";
    } else if (recorded === null) {
      state =
        transition !== null && (now - transition) / 1000 <= telemetryGraceSeconds
          ? "INITIALIZING"
          : "AWAITING_DATA";
    } else if (transition === null) {
      state = ageSeconds <= telemetryGraceSeconds ? "INITIALIZING" : "STALE";
    } else if (recorded < transition) {
      state =
        (now - transition) / 1000 <= telemetryGraceSeconds
          ? "INITIALIZING"
          : "STALE";
    } else {
      state = ageSeconds > telemetryFreshnessSeconds ? "STALE" : "ONLINE";
    }

    derived.state = state;
    derived.state_label = TELEMETRY_STATE_LABELS[state];
    derived.title = TELEMETRY_STATE_TITLES[state];
    derived.is_live = state === "ONLINE";
    derived.is_historical = !derived.is_live;
    derived.age_seconds = ageSeconds === null ? null : Math.floor(ageSeconds);
    derived.age_label = telemetryAgeLabel(ageSeconds);

    var sourceValues = view.display_values || {};
    var displayValues = {};
    TELEMETRY_LIVE_FIELDS.forEach(function (field) {
      var value = sourceValues[field];
      displayValues[field] =
        derived.is_live && value !== null && value !== undefined ? value : null;
    });

    var energy = view.energy_kwh;
    if (energy === null || energy === undefined) energy = sourceValues.energy_kwh;
    var hasEnergy = energy !== null && energy !== undefined;
    var cost = view.est_cost;
    if (
      (cost === null || cost === undefined) &&
      hasEnergy &&
      electricityRate !== null &&
      electricityRate !== undefined &&
      isFinite(electricityRate)
    ) {
      cost = Math.round(energy * electricityRate * 100) / 100;
    }
    displayValues.energy_kwh = hasEnergy ? energy : null;
    displayValues.est_cost = hasEnergy && cost !== null && cost !== undefined ? cost : null;
    derived.display_values = displayValues;
    derived.energy_kwh = hasEnergy ? energy : null;
    derived.est_cost = displayValues.est_cost;
    if (!hasEnergy) {
      derived.energy_label = "No verified cumulative reading";
    } else if (view.energy_reset_detected === true) {
      derived.energy_label = "Meter reset — new cumulative baseline";
    } else if (derived.is_live) {
      derived.energy_label = "Live cumulative";
    } else {
      derived.energy_label = "Historical cumulative";
    }
    return derived;
  }

  function renderTelemetry(card, device, telemetry) {
    if (!card || !telemetry || !telemetry.sockets) return;
    Object.keys(telemetry.sockets).forEach(function (socketNum) {
      var view = deriveTelemetryView(telemetry.sockets[socketNum], device);
      if (!view) return;
      var section = card.querySelector('[data-energy-socket="' + socketNum + '"]');
      if (!section) return;
      section.setAttribute("data-telemetry-state", view.state);

      setEnergyFields(section, view);

      var statusEl = section.querySelector('[data-field="measurement-state"]');
      if (!statusEl) {
        var flag = card.querySelector(
          '[data-telemetry-socket="' + socketNum + '"] [data-field="measurement-state"]'
        );
        statusEl = flag;
      }
      if (statusEl) {
        statusEl.textContent = view.state_label;
        statusEl.setAttribute("data-state", view.state);
      }
      var ageEl = section.querySelector('[data-field="measurement-age"]');
      if (!ageEl) {
        var flagAge = card.querySelector(
          '[data-telemetry-socket="' + socketNum + '"] [data-field="measurement-age"]'
        );
        ageEl = flagAge;
      }
      if (ageEl) ageEl.textContent = view.age_label;
    });
  }

  function setEnergyFields(section, view) {
    var energyNotes = section.querySelectorAll('[data-field="energy-note"]');
    Array.prototype.forEach.call(energyNotes, function (note) {
      note.textContent = view.energy_label;
      note.title = view.energy_age_label;
    });
    var energyAges = section.querySelectorAll('[data-field="energy-age"]');
    Array.prototype.forEach.call(energyAges, function (age) {
      age.textContent = view.energy_age_label;
    });

    var fields = {
      voltage: 2,
      current: 2,
      power_watts: 1,
      frequency: 2,
      power_factor: 2,
      energy_kwh: 3,
      est_cost: 2,
    };
    var historicalFields = { energy_kwh: true, est_cost: true };

    Object.keys(fields).forEach(function (fieldName) {
      var el = section.querySelector('[data-field="' + fieldName + '"]');
      if (!el) return;
      var value = view.display_values[fieldName];
      el.style.fontStyle = "";
      el.style.opacity = "1";

      if (value === null || value === undefined) {
        el.textContent = "—";
        el.setAttribute("data-state", "missing");
        el.title = historicalFields[fieldName]
          ? view.energy_label
          : "Live value unavailable in " + view.state_label;
        el.style.opacity = "0.5";
        return;
      }

      el.textContent = Number(value).toFixed(fields[fieldName]);
      el.setAttribute("data-state", view.state);
      el.title = historicalFields[fieldName] ? view.energy_label : view.title;
      if (!view.is_live && !historicalFields[fieldName]) {
        el.style.fontStyle = "italic";
      }
    });
  }

  function pollEnergyReadings() {
    var cards = allCards();
    if (!cards.length) return;

    fetch(API_BASE + "/monitoring/latest", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) return null;
        return response.json();
      })
      .then(function (data) {
        if (!data || !data.ok) return;

        if (typeof data.electricity_rate_php_kwh === "number") {
          electricityRate = data.electricity_rate_php_kwh;
        }
        if (typeof data.telemetry_freshness_seconds === "number") {
          telemetryFreshnessSeconds = data.telemetry_freshness_seconds;
        }
        if (typeof data.telemetry_initializing_grace_seconds === "number") {
          telemetryGraceSeconds = data.telemetry_initializing_grace_seconds;
        }

        cards.forEach(function (card) {
          var deviceId = card.getAttribute("data-device-id");
          var outletData = data.outlets && data.outlets[deviceId];
          if (!outletData || !outletData.telemetry) return;
          telemetryState[deviceId] = outletData.telemetry;
          renderTelemetry(card, deviceState[deviceId] || {}, outletData.telemetry);
        });
      })
      .catch(function () {
        // Silently fail on energy poll errors
      });
  }

  function refreshTelemetryExpiry() {
    Object.keys(telemetryState).forEach(function (deviceId) {
      var card = findCard(deviceId);
      if (!card) return;
      renderTelemetry(card, deviceState[deviceId] || {}, telemetryState[deviceId]);
    });
  }

  // ---- Start polling ----

  if (allCards().length) {
    updateSummaryFromCards();
    updateBulkButtons();
    window.setInterval(pollDeviceStatus, POLL_INTERVAL);
    window.setInterval(pollEnergyReadings, ENERGY_POLL_INTERVAL);
    window.setInterval(checkConnectivityExpiry, EXPIRY_CHECK_INTERVAL);
    window.setInterval(refreshTelemetryExpiry, EXPIRY_CHECK_INTERVAL);
    startDashboardUpdates();
    // The snapshot is the initial source of truth: it applies the same
    // connectivity, relay, and command fields as SSE and polling.
    fetchSnapshot();
    pollEnergyReadings();
  }
})();
