"use strict";

const $ = (id) => document.getElementById(id);
const setText = (id, value) => { $(id).textContent = value; };
const count = new Intl.NumberFormat();
const percent = (value) => `${(value * 100).toFixed(1)}%`;
let state;
let selectedPort;
let busy = false;
let nextRequest = 0;
let renderedRequest = 0;
let noticeTimer;

function element(tag, properties = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(properties)) {
    if (key === "text") node.textContent = value;
    else if (key === "class") node.className = value;
    else node.setAttribute(key, value);
  }
  node.append(...children);
  return node;
}

function changeContent(id, values, build) {
  const node = $(id);
  const signature = JSON.stringify(values);
  if (node.dataset.signature !== signature) {
    node.replaceChildren(...build());
    node.dataset.signature = signature;
  }
}

function notice(text, error = false) {
  clearTimeout(noticeTimer);
  const node = $("notice");
  node.hidden = !text;
  node.textContent = text;
  node.classList.toggle("error", error);
  if (!error && text) noticeTimer = setTimeout(() => { node.hidden = true; }, 3500);
}

async function fetchJSON(path, options) {
  const response = await fetch(path, {cache: "no-store", ...options});
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "WiSpy could not complete the request.");
  return body;
}

async function refresh() {
  const request = ++nextRequest;
  try {
    const result = await fetchJSON("/api/state");
    if (request < renderedRequest) return;
    renderedRequest = request;
    state = result;
    $("server-dot").classList.add("good");
    render();
  } catch (error) {
    if (request < renderedRequest) return;
    $("server-dot").classList.remove("good");
    notice(`Dashboard connection failed. ${error.message}`, true);
  }
}

async function action(path, data = {}, message = "") {
  if (busy) return;
  busy = true;
  if (state) renderControls();
  try {
    await fetchJSON(`/api/${path}`, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
    });
    notice(message);
  } catch (error) {
    notice(error.message, true);
  } finally {
    busy = false;
    await refresh();
  }
}

function drawSignal(points) {
  const canvas = $("signal");
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const density = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * density);
  canvas.height = Math.round(height * density);
  const context = canvas.getContext("2d");
  context.scale(density, density);
  const x0 = 38;
  const x1 = width - 21;
  const y0 = 12;
  const y1 = height - 24;
  const values = points.map((point) => point[1]);
  const top = points.length ? Math.max(-40, Math.ceil(Math.max(...values) / 10) * 10 + 10) : -40;
  const bottom = points.length ? Math.min(top - 30, Math.floor(Math.min(...values) / 10) * 10) : -90;
  const toX = (t) => x1 + (t / 12) * (x1 - x0);
  const toY = (value) => y1 - ((value - bottom) / (top - bottom)) * (y1 - y0);
  context.font = "10px Consolas, monospace";
  context.fillStyle = "#91a4ad";
  context.strokeStyle = "#28353c";
  context.lineWidth = 1;
  context.textAlign = "right";
  for (let value = bottom; value <= top; value += 10) {
    const y = toY(value);
    context.beginPath(); context.moveTo(x0, y); context.lineTo(x1, y); context.stroke();
    context.fillText(`${value}`, x0 - 6, y + 3);
  }
  context.textAlign = "center";
  for (const time of [-12, -9, -6, -3, 0]) {
    const x = toX(time);
    context.beginPath(); context.moveTo(x, y0); context.lineTo(x, y1); context.stroke();
    context.fillText(time === 0 ? "Now" : `${time}s`, x, height - 7);
  }
  if (!points.length) return;
  const coords = points.map(([t, rssi]) => [toX(t), toY(rssi)]);
  const fill = context.createLinearGradient(0, y0, 0, y1);
  fill.addColorStop(0, "#74ead15c");
  fill.addColorStop(1, "#74ead104");
  // A pause in the packet stream should leave a visible gap in the trace.
  const segments = [];
  coords.forEach((point, index) => {
    if (!index || points[index][0] - points[index - 1][0] > 0.8) segments.push([]);
    segments.at(-1).push(point);
  });
  for (const segment of segments) {
    context.beginPath();
    segment.forEach(([x, y], i) => i ? context.lineTo(x, y) : context.moveTo(x, y));
    if (segment.length > 1) {
      context.lineTo(segment.at(-1)[0], y1); context.lineTo(segment[0][0], y1); context.closePath();
      context.fillStyle = fill; context.fill();
    }
    context.beginPath();
    segment.forEach(([x, y], i) => i ? context.lineTo(x, y) : context.moveTo(x, y));
    context.strokeStyle = "#74ead1";
    context.lineWidth = 1.5;
    context.stroke();
  }
  context.beginPath(); context.arc(...coords.at(-1), 3, 0, Math.PI * 2);
  context.fillStyle = "#9af4e2"; context.fill();
}

function renderControls() {
  const linked = state.telemetry.rssi !== null && Boolean(state.port);
  const uploadBusy = state.flash?.status === "running";
  const trainBusy = state.training?.status === "running";
  $("connect").disabled = busy || !selectedPort || Boolean(state.port) || (uploadBusy && state.flash.port === selectedPort);
  $("disconnect").disabled = busy || !state.port;
  $("flash").disabled = busy || state.demo || !selectedPort || state.port === selectedPort || uploadBusy || !state.firmware[$("role").value];
  $("start").disabled = busy || !linked || Boolean(state.recording);
  $("stop").disabled = busy || !state.recording;
  $("train").disabled = busy || trainBusy || Boolean(state.recording) || state.captures.length < 2;
  $("toggle-model").disabled = busy || !state.activity_model;
  for (const field of ["subject", "room", "notes"]) $(field).disabled = Boolean(state.recording);
  for (const button of $("labels").querySelectorAll("button")) button.disabled = busy || !state.recording;
}

function renderDevices() {
  if (!state.ports.some((device) => device.port === selectedPort)) {
    selectedPort = state.port || state.ports.find((device) => device.usb)?.port || state.ports[0]?.port;
  }
  changeContent("device-list", [state.ports, selectedPort, state.port, state.hello?.role], () => {
    if (!state.ports.length) return [element("div", {class: "empty", text: "No serial ports found. Plug in an ESP32 with a USB data cable."})];
    return state.ports.map((device) => {
      const open = state.port === device.port;
      const role = open && state.hello ? state.hello.role : device.role;
      const button = element("button", {class: "device-row", type: "button", "aria-pressed": String(device.port === selectedPort)}, [
        element("i", {class: `status-dot${open ? " good" : ""}`, "aria-hidden": "true"}),
        element("div", {}, [element("strong", {text: device.port}), element("small", {text: device.description})]),
        element("span", {class: "pill subtle", text: role || (open ? "Monitor open" : (device.usb ? "USB" : "Serial"))}),
      ]);
      button.addEventListener("click", () => { selectedPort = device.port; renderDevices(); renderControls(); });
      return button;
    });
  });
  setText("firmware-ready", state.demo ? "Demo" : (Object.values(state.firmware).every(Boolean) ? "ESP32 · images ready" : "ESP32 · images missing"));
  setText("flash-status", state.flash?.status || "");
  setText("flash-log", state.flash ? [...state.flash.log, ...(state.flash.error ? [state.flash.error] : [])].join("\n") || "Starting esptool…" : "No upload in progress.");
}

function renderCapture() {
  const recording = state.recording;
  setText("recorded", recording ? count.format(recording.packets) : "—");
  setText("recording-detail", recording ? `${recording.elapsed_s}s · ${recording.subject} / ${recording.room}` : "No active recording");
  setText("record-badge", recording ? "Recording" : "Idle");
  $("record-badge").classList.toggle("recording", Boolean(recording));
  setText("current-label", recording ? state.labels[recording.label] : "No active label");
  changeContent("labels", [state.labels, recording?.label], () => Object.entries(state.labels).map(([key, name]) => {
    const button = element("button", {class: "label-button", text: name, type: "button", "aria-pressed": String(recording?.label === key)});
    button.addEventListener("click", () => action("capture/label", {label: key}));
    return button;
  }));
  setText("capture-count", `${state.captures.length} ${state.captures.length === 1 ? "session" : "sessions"}`);
  changeContent("history", state.captures, () => {
    if (!state.captures.length) return [element("div", {class: "empty", text: "Saved recordings will appear here."})];
    const headers = ["Started", "Participant / room", "Packets", "Download"];
    const head = element("thead", {}, [element("tr", {}, headers.map((text) => element("th", {scope: "col", text})))]);
    const rows = state.captures.map((item) => {
      const start = new Date(item.started_utc).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"});
      return element("tr", {}, [
        element("td", {text: start, title: item.session}),
        element("td", {text: `${item.subject} / ${item.room}`}),
        element("td", {text: count.format(item.packets)}),
        element("td", {}, [element("a", {href: `/captures/${item.session}.csv`, text: "CSV", "aria-label": `CSV for ${item.session}`}),
          element("a", {href: `/captures/${item.session}.json`, text: "JSON", "aria-label": `Metadata for ${item.session}`})]),
      ]);
    });
    return [element("table", {}, [head, element("tbody", {}, rows)])];
  });
}

function renderModel() {
  const model = state.activity_model;
  const prediction = state.prediction;
  setText("toggle-model", state.active_model ? "Disable live prediction" : "Enable live prediction");
  setText("prediction-badge", prediction ? `${state.labels[prediction.label] || prediction.label} · ${percent(prediction.score)}`
    : state.active_model ? "Waiting for a complete window" : "Live prediction off");
  $("prediction-badge").classList.toggle("online", Boolean(prediction));
  setText("model-message", state.training?.error || (state.training?.status === "running" ? "Training and evaluating…"
    : model ? `Holdout ${model.test_group} · ${model.test_windows} windows` : "Save labeled recordings from at least two independent groups."));
  $("model-result").hidden = !model;
  changeContent("model-result", model, () => {
    if (!model) return [];
    const base = `/models/${model.run}/activity_`;
    return [element("strong", {text: `${model.algorithm} · ${percent(model.accuracy)} accuracy`}),
      element("p", {text: `${percent(model.balanced_accuracy)} balanced accuracy · ${model.macro_f1.toFixed(3)} macro F1`}),
      element("p", {text: model.labels.map((label) => state.labels[label] || label).join(", ")}),
      element("div", {class: "artifact-links"}, [element("a", {href: `${base}metrics.json`, text: "Metrics"}),
        element("a", {href: `${base}predictions.csv`, text: "Predictions"}),
        element("a", {href: `${base}model.joblib`, text: "Fitted model"})])];
  });
}

function render() {
  const telemetry = state.telemetry;
  const hasSignal = telemetry.rssi !== null;
  const monitor = $("connection-status");
  monitor.classList.toggle("online", hasSignal);
  monitor.replaceChildren(element("i", {class: "status-dot"}),
    hasSignal ? `${state.port} · Receiving CSI` : state.port ? `${state.port} · ${state.hello?.role || "Waiting"}` : "Receiver offline");
  $("mode").hidden = !state.demo;
  setText("sidebar-mode", state.demo ? "Simulated receiver" : "ESP32 · USB serial");
  setText("port-count", state.ports.length);
  setText("port-detail", state.demo ? "Demo connection" : `${state.ports.filter((device) => device.usb).length} USB detected`);
  setText("packet-rate", hasSignal ? telemetry.rate.toFixed(1) : "—");
  setText("rssi", hasSignal ? `${telemetry.rssi}` : "—");
  setText("channel-detail", hasSignal ? `dBm · channel ${telemetry.channel}` : "Waiting for CSI");
  setText("receiver-id", telemetry.receiver || (state.hello?.role === "receiver" ? state.hello.mac : "—"));
  setText("peer-id", telemetry.peer || "—");
  setText("missing", count.format(telemetry.missing));
  setText("invalid", count.format(telemetry.invalid));
  $("chart-empty").hidden = Boolean(telemetry.signal.length);
  drawSignal(telemetry.signal);
  renderDevices();
  renderCapture();
  renderModel();
  renderControls();
  changeContent("events", state.events, () => state.events.map((entry) => element("li", {}, [
    element("time", {text: entry.time}), element("span", {text: entry.message}),
  ])));
}

$("connect").addEventListener("click", () => action("connect", {port: selectedPort}, "Serial monitor opened."));
$("disconnect").addEventListener("click", () => action("disconnect"));
$("role").addEventListener("change", renderControls);
$("flash").addEventListener("click", () => {
  const dialog = $("flash-dialog");
  dialog.dataset.port = selectedPort;
  dialog.dataset.role = $("role").value;
  dialog.returnValue = "cancel";
  setText("flash-dialog-text", `Upload ${dialog.dataset.role} firmware to ${dialog.dataset.port}. The current firmware on that board will be replaced.`);
  dialog.showModal();
});
$("flash-dialog").addEventListener("close", (event) => {
  const dialog = event.currentTarget;
  if (dialog.returnValue !== "confirm") return;
  $("firmware-details").open = true;
  action("flash", {port: dialog.dataset.port, role: dialog.dataset.role, confirm: true}, "Firmware upload started.");
});
$("capture-form").addEventListener("submit", (event) => {
  event.preventDefault();
  action("capture/start", {subject: $("subject").value.trim(), room: $("room").value.trim(), notes: $("notes").value.trim()});
});
$("stop").addEventListener("click", () => action("capture/stop", {}, "Capture saved."));
$("model-form").addEventListener("submit", (event) => {
  event.preventDefault();
  action("train", {group: $("group").value, holdout: $("holdout").value.trim(), window_seconds: Number($("window-seconds").value)});
});
$("toggle-model").addEventListener("click", () => action("model", {enabled: !state.active_model}));
for (const link of document.querySelectorAll(".nav-link")) {
  link.addEventListener("click", () => {
    for (const other of document.querySelectorAll(".nav-link")) other.classList.toggle("active", other === link);
  });
}
new ResizeObserver(() => drawSignal(state?.telemetry.signal || [])).observe($("signal"));

async function poll() {
  await refresh();
  setTimeout(poll, 800);
}
poll();
