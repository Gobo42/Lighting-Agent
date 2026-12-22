"use strict";

const byId = id => document.getElementById(id);
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
})[c]);
const clone = value => JSON.parse(JSON.stringify(value));
const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "Etc/UTC";
let devices = [], scripts = [], zones = [], frames = [];
let scriptId = null, dirty = false, resolvedCode = "", resolvedInput = "", previewTimer = null;
let loadedLocation = null;
let deviceSettings = {};

function note(message, error = false) {
  const element = byId("message");
  element.textContent = message;
  element.classList.toggle("error", error);
}

async function api(path, body, method) {
  const response = await fetch(path, {
    method: method ?? (body === undefined ? "GET" : "POST"),
    redirect: "manual",
    headers: body === undefined ? {} : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (response.type === "opaqueredirect" || response.status === 401) {
    window.location.assign("/");
    throw Error("Sign-in expired; opening the login page");
  }
  if (!(response.headers.get("Content-Type") || "").includes("application/json")) {
    throw Error("Session expired or the server returned an unexpected response");
  }
  const data = await response.json();
  if (!response.ok) {
    const error = Error(data.error || "Request failed");
    error.status = response.status;
    throw error;
  }
  return data;
}

function option(value, label, selected = false) {
  return `<option value="${esc(value)}"${selected ? " selected" : ""}>${esc(label)}</option>`;
}

function setZone(zone) {
  if (!zones.includes(zone)) zones.push(zone);
  zones.sort();
  byId("timezone-select").innerHTML = zones.map(item => option(item, item, item === zone)).join("");
}

function filterZones(text) {
  const current = byId("timezone-select").value || browserZone;
  const shown = zones.filter(zone => zone.toLowerCase().includes(text.toLowerCase()));
  if (!shown.includes(current)) shown.unshift(current);
  byId("timezone-select").innerHTML = shown.map(zone => option(zone, zone, zone === current)).join("");
}

function markDirty() {
  dirty = true;
  byId("save-script").textContent = "Save changes";
  syncJson();
  schedulePreview();
}

function clockText(seconds) {
  return [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60]
    .map(number => String(number).padStart(2, "0")).join(":");
}

function clockSeconds(text) {
  if (!/^\d{2}:\d{2}(?::\d{2})?$/.test(text)) throw Error("Enter a valid clock time");
  const parts = text.split(":").map(Number);
  if (parts[0] > 23 || parts[1] > 59 || (parts[2] || 0) > 59) throw Error("Enter a valid clock time");
  return parts[0] * 3600 + parts[1] * 60 + (parts[2] || 0);
}

const deviceFor = id => devices.find(device => device.id === id);
const actionsFor = id => Object.keys(deviceFor(id)?.capabilities || {});
function defaultValue(action, id) {
  if (action === "power") return true;
  if (action === "color_hsv") return {hue: 30, saturation: 600, brightness: 500};
  return deviceFor(id)?.capabilities?.[action]?.minimum ?? 0;
}

function newFrame(anchor) {
  const device = devices.find(item => item.enabled) ?? devices[0];
  if (!device) throw Error("Configure a device before adding a block");
  const action = actionsFor(device.id)[0] || "power";
  const occupied = (candidate, time, offset) => frames.some(frame =>
    frame.device_id === device.id && frame.anchor === candidate &&
    frame.at_second === time && frame.offset_seconds === offset &&
    frame.actions.some(item => item.action === action));
  let at_second = anchor === "clock" ? 64800 : 86400;
  let offset_seconds = 0;
  if (anchor === "clock") {
    for (let attempt = 0; attempt < 24 && occupied("clock", at_second, 0); attempt++) {
      at_second = (at_second + 3600) % 86400;
    }
    if (occupied("clock", at_second, 0)) throw Error("Choose another device or edit a clock block first");
  } else {
    const anchors = ["sunrise", "noon", "sunset", "dusk", "dawn"];
    anchor = anchors.find(candidate => !occupied(candidate, at_second, 0)) ?? "sunrise";
    while (occupied(anchor, at_second, offset_seconds)) {
      offset_seconds += 900;
      if (offset_seconds > 7200) throw Error("Choose another device or edit a solar block first");
    }
  }
  return {device_id: device.id, anchor, at_second,
    offset_seconds, actions: [{kind: "independent", action, value: defaultValue(action, device.id)}]};
}

function duplicateFrame(index) {
  const copy = clone(frames[index]);
  const occupied = () => frames.some(frame => frame.device_id === copy.device_id &&
    frame.anchor === copy.anchor && frame.at_second === copy.at_second &&
    frame.offset_seconds === copy.offset_seconds &&
    copy.actions.some(item => frame.actions.some(other => other.action === item.action)));
  if (copy.anchor === "clock") {
    for (let attempt = 0; attempt < 24; attempt++) {
      copy.at_second = (copy.at_second + 3600) % 86400;
      if (!occupied()) break;
    }
  } else {
    const original = copy.offset_seconds;
    for (let minutes = 15; minutes <= 120 && occupied(); minutes += 15) {
      for (const offset of [original + minutes * 60, original - minutes * 60]) {
        if (Math.abs(offset) > 7200) continue;
        copy.offset_seconds = offset;
        if (!occupied()) break;
      }
    }
  }
  if (occupied() || Math.abs(copy.offset_seconds) > 7200) {
    throw Error("No free time near this block; adjust an existing block first");
  }
  frames.splice(index + 1, 0, copy);
}

function valueFields(item, index, actionIndex, deviceId) {
  const data = `data-index="${index}" data-action-index="${actionIndex}"`;
  if (item.action === "power") {
    return `<label>Value<select ${data} data-field="power">${option("true", "On", item.value === true)}${option("false", "Off", item.value === false)}</select></label>`;
  }
  if (item.action === "color_hsv") {
    return `<div class="wide"><label>Color · HSV</label><div class="value-grid">
      <label>Hue<input ${data} data-field="hue" type="number" min="0" max="360" value="${esc(item.value?.hue ?? 30)}"></label>
      <label>Saturation<input ${data} data-field="saturation" type="number" min="0" max="1000" value="${esc(item.value?.saturation ?? 600)}"></label>
      <label>Brightness<input ${data} data-field="brightness" type="number" min="10" max="1000" value="${esc(item.value?.brightness ?? 500)}"></label>
    </div></div>`;
  }
  const cap = deviceFor(deviceId)?.capabilities?.[item.action] || {};
  return `<label>Target value<input ${data} data-field="number" type="number"
    min="${esc(cap.minimum ?? 0)}" max="${esc(cap.maximum ?? 1000)}" value="${esc(item.value)}"></label>`;
}

function actionHtml(item, index, actionIndex, frame) {
  const choices = actionsFor(frame.device_id).filter(action =>
    action === item.action || !frame.actions.some(other => other.action === action));
  const data = `data-index="${index}" data-action-index="${actionIndex}"`;
  return `<div class="action-row"><div class="action-head"><strong>Action ${actionIndex + 1}</strong>
    ${frame.actions.length > 1 ? `<button class="danger" data-remove-action="${index}:${actionIndex}">Remove action</button>` : ""}</div>
    <div class="block-grid"><label>Action<select ${data} data-field="action">${choices.map(action =>
      option(action, action.replaceAll("_", " "), item.action === action)).join("")}</select></label>
    <label>Transition<select ${data} data-field="kind">${option("independent", "Step immediately", item.kind === "independent")}${item.action === "power" ? "" : option("dependent", "Fade from previous target", item.kind === "dependent")}</select></label>
    ${valueFields(item, index, actionIndex, frame.device_id)}</div></div>`;
}

function blockHtml(frame, index) {
  const solar = frame.anchor !== "clock";
  const hours = frame.randomize_hours !== undefined;
  const radius = frame.randomize_hours ?? frame.randomize_minutes ?? 0;
  const timing = solar
    ? `<label>Solar event<select data-index="${index}" data-field="anchor">${["dawn", "sunrise", "noon", "sunset", "dusk"].map(anchor => option(anchor, anchor === "noon" ? "Solar noon" : anchor, frame.anchor === anchor)).join("")}</select></label>
       <label>Offset · minutes<input data-index="${index}" data-field="offset" type="number" min="-120" max="120" step="any" value="${esc(frame.offset_seconds / 60)}"></label>`
    : `<label>Local time<input data-index="${index}" data-field="clock" type="time" step="1" value="${esc(clockText(frame.at_second))}"></label>`;
  return `<article class="block" id="block-${index}">
    <div class="block-head"><div class="block-title"><span class="badge">${String(index + 1).padStart(2, "0")}</span><h3>${solar ? "Solar" : "Clock"} block</h3></div>
      <div class="row"><button class="quiet" data-duplicate="${index}">Duplicate</button><button class="danger" data-remove="${index}">Remove</button></div></div>
    <div class="block-grid">
      <label>Device<select data-index="${index}" data-field="device_id">${devices.map(device => option(device.id, device.name, frame.device_id === device.id)).join("")}</select></label>
      <label>Time source<select data-index="${index}" data-field="source">${option("clock", "Clock time", !solar)}${option("solar", "Solar event", solar)}</select></label>
      ${timing}
    </div>
    <div class="random-window">
      <label>Randomize ±<input data-index="${index}" data-field="radius" type="number" min="0" max="${hours ? 12 : 720}" step="${hours ? "any" : 1}" value="${esc(radius)}"></label>
      <label>Unit<select data-index="${index}" data-field="unit">
        ${option("minutes", "Minutes", !hours)}${option("hours", "Hours", hours)}
      </select></label>
      <span class="hint">One time per day for the entire block. Set to 0 for fixed timing.</span>
    </div>
    <div class="block-actions-list">${frame.actions.map((item, actionIndex) => actionHtml(item, index, actionIndex, frame)).join("")}</div>
    <button class="quiet" data-add-action="${index}" ${frame.actions.length >= actionsFor(frame.device_id).length ? "disabled" : ""}>+ Add action at this time</button></article>`;
}

function renderBlocks() {
  byId("blocks").innerHTML = frames.length ? frames.map(blockHtml).join("")
    : '<div class="empty">No blocks yet. Add a clock or solar block above.</div>';
  renderDeviceScales();
  syncJson();
}

function renderDeviceScales() {
  const used = [...new Set(frames.map(frame => frame.device_id))]
    .map(deviceFor).filter(device => device?.capabilities?.brightness);
  byId("device-scales").innerHTML = used.length ? used.map(device =>
    `<label>${esc(device.name)} · ${esc(device.id)}<input data-scale="${esc(device.id)}" type="number" min="0.01" max="10" step="0.01" value="${esc(deviceSettings[device.id]?.brightness_scale ?? 1)}"></label>`
  ).join("") : '<p class="hint">Add a brightness-capable device to a block to set its scale.</p>';
}

function getPayload() {
  const name = byId("script-name").value.trim();
  const timezone = byId("timezone-select").value;
  if (!name) throw Error("Enter a script name");
  if (!timezone) throw Error("Choose a timezone");
  const locationText = byId("plus-code").value.trim();
  if (locationText && (!resolvedCode || resolvedInput !== locationText)) {
    throw Error("Resolve the Plus Code before previewing or saving");
  }
  const used = new Set(frames.map(frame => frame.device_id));
  const settings = Object.fromEntries(Object.entries(deviceSettings)
    .filter(([id, value]) => used.has(id) && value.brightness_scale !== 1));
  return {
    ...(scriptId ? {id: scriptId} : {}), name, timezone,
    enabled: byId("script-enabled").checked, twilight: byId("twilight").value,
    mode: byId("script-mode").value || null,
    device_settings: settings,
    location: locationText ? (loadedLocation && resolvedCode === resolvedInput
      ? clone(loadedLocation) : {plus_code: resolvedCode}) : null,
    keyframes: frames.map(frame => clone(frame))
  };
}

function syncJson() {
  if (!byId("json-details").open) return;
  try {byId("script-json").value = JSON.stringify(getPayload(), null, 2);}
  catch {byId("script-json").value = "Complete the script fields to view JSON.";}
}

function loadScript(script) {
  scriptId = script?.id ?? null;
  byId("script-select").value = scriptId ?? "";
  byId("script-name").value = script?.name ?? "New lighting script";
  byId("script-enabled").checked = script?.enabled ?? false;
  setZone(script?.timezone ?? (zones.includes(browserZone) ? browserZone : "Etc/UTC"));
  byId("timezone-search").value = "";
  byId("twilight").value = script?.twilight ?? "civil";
  byId("script-mode").value = script?.mode ?? "";
  deviceSettings = clone(script?.device_settings ?? {});
  resolvedCode = script?.location_code ?? "";
  resolvedInput = resolvedCode;
  loadedLocation = script?.location ? clone(script.location) : null;
  byId("plus-code").value = resolvedCode;
  byId("location-message").textContent = resolvedCode ? "Stored location: " + resolvedCode : "";
  byId("location-message").className = resolvedCode ? "hint good" : "hint";
  const grouped = new Map();
  for (const frame of script?.keyframes ?? []) {
    const anchor = frame.anchor ?? "clock";
    const at_second = frame.at_second ?? 86400;
    const offset_seconds = frame.offset_seconds ?? 0;
    const minutes = frame.randomize_minutes ?? (frame.randomize_hours ?? 0) * 60;
    const randomization = !minutes ? {} : minutes % 60 === 0
      ? {randomize_hours: minutes / 60} : {randomize_minutes: minutes};
    const key = JSON.stringify([frame.device_id, anchor, at_second, offset_seconds, minutes]);
    if (!grouped.has(key)) grouped.set(key, {device_id: frame.device_id, anchor,
      at_second, offset_seconds, ...randomization, actions: []});
    for (const item of frame.actions ?? [frame]) {
      grouped.get(key).actions.push({kind: item.kind, action: item.action, value: clone(item.value)});
    }
  }
  frames = [...grouped.values()];
  dirty = false;
  byId("save-script").textContent = "Save script";
  byId("delete-script").disabled = !scriptId;
  renderBlocks();
  schedulePreview();
}

function renderScriptSelect() {
  const current = scriptId ?? "";
  byId("script-select").innerHTML = '<option value="">New script</option>' +
    scripts.map(script => option(script.id, script.name + (script.enabled ? " · enabled" : ""),
      script.id === current)).join("");
  byId("script-select").value = current;
}

function renderDevices() {
  byId("devices").innerHTML = devices.map(device => {
    const caps = device.capabilities || {};
    return `<article class="card" data-device-card="${esc(device.id)}">
      <h3>${esc(device.name)}</h3><small>${esc(device.id)} · ${esc(device.adapter)}</small>
      <p class="device-info">${device.enabled ? "Power: " + (device.power_on === null ? "unknown" : device.power_on ? "on" : "off") : "Disabled · no commands"}
      ${caps.brightness ? " · Brightness: " + esc(device.brightness ?? "—") : ""}${device.mode ? " · " + esc(device.mode) : ""}</p>
      ${device.last_error ? `<p class="hint error">Read failed: ${esc(device.last_error)} · <a href="/devices">check device address</a></p>` : ""}
      ${device.enabled ? `<div class="row"><button data-command="on">On</button><button class="secondary" data-command="off">Off</button></div>` : ""}
      ${device.enabled && caps.brightness ? `<div class="row"><label>Brightness<input data-manual="brightness" type="number" min="${caps.brightness.minimum}" max="${caps.brightness.maximum}" value="${device.brightness ?? caps.brightness.minimum}"></label><button data-command="brightness">Set</button></div>` : ""}
      ${device.enabled && caps.color_temperature ? `<div class="row"><label>Color temperature<input data-manual="color_temperature" type="number" min="0" max="1000" value="${device.color_temperature ?? 0}"></label><button data-command="color_temperature">Set</button></div>` : ""}
      <small>Observed: ${esc(device.observed_at ?? "never")}</small></article>`;
  }).join("") || '<div class="empty">No devices configured.</div>';
}

function renderCommands(rows) {
  byId("commands").innerHTML = rows.map(command => `<tr>
    <td>${esc(command.id)}</td><td>${esc(command.device_id)}</td>
    <td>${esc(command.action)}</td><td>${esc(JSON.stringify(command.value))}</td>
    <td>${esc(command.status)}</td><td>${esc(command.error_code ?? "")}</td></tr>`).join("")
    || '<tr><td colspan="6">No commands yet</td></tr>';
}

function solarTime(value, zone) {
  if (!value) return "—";
  try {
    return new Intl.DateTimeFormat(undefined, {timeZone: zone, hour: "2-digit", minute: "2-digit"})
      .format(new Date(value));
  } catch {return "—";}
}

async function refreshSolar() {
  try {
    const rows = await api("/api/solar");
    byId("solar").innerHTML = rows.map(row => `<tr>
      <td>${esc(row.name)}</td><td>${esc(row.local_date)}<br><small>${esc(row.timezone)} · ${esc(row.status)}</small></td>
      ${["dawn", "sunrise", "noon", "sunset", "dusk"].map(key => `<td>${esc(solarTime(row[key + "_at"], row.timezone))}</td>`).join("")}</tr>`).join("")
      || '<tr><td colspan="7">No location-based scripts yet</td></tr>';
  } catch (error) {
    byId("solar").innerHTML = `<tr><td colspan="7">${esc(error.message)}</td></tr>`;
  }
}

async function refresh() {
  try {
    const [state, commands, loaded] = await Promise.all([
      api("/api/state"), api("/api/commands"), api("/api/scripts")
    ]);
    devices = state.filter(device => Object.keys(device.capabilities || {}).length > 0);
    scripts = loaded;
    renderDevices();
    renderCommands(commands);
    renderScriptSelect();
    note("Connected · " + new Date().toLocaleTimeString());
    return true;
  } catch (error) {
    note("Connection error: " + error.message, true);
    return false;
  }
}

async function resolveLocation() {
  const text = byId("plus-code").value.trim();
  if (!text) {
    resolvedCode = "";
    resolvedInput = "";
    loadedLocation = null;
    byId("location-message").textContent = "";
    return;
  }
  byId("location-message").textContent = "Resolving location…";
  try {
    const result = await api("/api/location/resolve", {plus_code: text});
    resolvedCode = result.plus_code;
    resolvedInput = result.plus_code;
    loadedLocation = null;
    byId("plus-code").value = result.plus_code;
    const hint = result.timezone && zones.includes(result.timezone)
      ? " · Suggested timezone: " + result.timezone : "";
    byId("location-message").textContent = "Resolved " + result.plus_code + hint;
    byId("location-message").className = "hint good";
    markDirty();
  } catch (error) {
    resolvedCode = "";
    loadedLocation = null;
    byId("location-message").textContent = error.message;
    byId("location-message").className = "hint error";
    throw error;
  }
}

function localTime(value, zone, seconds = false) {
  return new Intl.DateTimeFormat(undefined, {
    timeZone: zone, weekday: "short", hour: "2-digit", minute: "2-digit",
    second: seconds ? "2-digit" : undefined
  }).format(new Date(value));
}

async function preview() {
  try {
    if (!frames.length) {
      byId("timeline").innerHTML = '<div class="empty">Add a block to preview the day.</div>';
      return;
    }
    const result = await api("/api/scripts/preview", getPayload());
    const entries = frames.flatMap((frame, blockIndex) =>
      frame.actions.map(item => ({frame, item, blockIndex})));
    byId("timeline").innerHTML = result.keyframes.map(item => {
      const entry = entries[item.index];
      const frame = entry.frame;
      const when = item.scheduled_at ? localTime(item.scheduled_at, result.timezone, !!item.window_start) : "Unavailable";
      const windowText = item.window_start
        ? `Daily window · ${localTime(item.window_start, result.timezone)} – ${localTime(item.window_end, result.timezone)}`
        : "";
      const source = frame.anchor === "clock" ? "Clock" : frame.anchor === "noon"
        ? "Solar noon" : frame.anchor[0].toUpperCase() + frame.anchor.slice(1);
      const offset = frame.anchor === "clock" || !frame.offset_seconds ? ""
        : " · " + (frame.offset_seconds > 0 ? "+" : "") + frame.offset_seconds / 60 + " min";
      const transition = item.kind === "dependent" ? "Fade to target" : "Step";
      const target = JSON.stringify(item.value);
      const scaled = JSON.stringify(item.scaled_value);
      return `<div class="timeline-item${item.scheduled_at ? "" : " unavailable"}">
        <time>${esc(when)}</time><div><strong>${esc(deviceFor(item.device_id)?.name ?? item.device_id)} · ${esc(item.action.replaceAll("_", " "))}</strong>
        <small>${esc(source + offset)} · ${transition} · ${esc(target)}${target === scaled ? "" : ` → scheduled ${esc(scaled)}`}</small>
        ${windowText ? `<small class="window-text">${esc(windowText)}</small>` : ""}</div>
        <button class="quiet" data-jump="${entry.blockIndex}">Edit</button></div>`;
    }).join("");
  } catch (error) {
    byId("timeline").innerHTML = `<div class="empty">${esc(error.message)}</div>`;
  }
}

function schedulePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(preview, 450);
}

async function saveScript() {
  let result;
  try {
    if (byId("plus-code").value.trim() &&
        (!resolvedCode || resolvedInput !== byId("plus-code").value.trim())) {
      await resolveLocation();
    }
    result = await api("/api/scripts", getPayload());
  } catch (error) {
    note(error.status ? "Could not save: " + error.message :
      "Save response unavailable: " + error.message + ". Check the script list before retrying; the save may have completed.", true);
    return;
  }
  dirty = false;
  note("Saved script " + result.id);
  const refreshed = await refresh();
  await refreshSolar();
  if (refreshed) {
    const saved = scripts.find(script => script.id === result.id);
    if (saved) loadScript(saved);
  } else {
    note("Saved script " + result.id + ", but the list could not refresh. Reload when connected.", true);
  }
}

async function deleteScript() {
  const selected = scripts.find(script => script.id === scriptId);
  if (!selected) return;
  const warning = selected.enabled ? " This script is enabled; deleting it stops future scheduling." : "";
  if (!confirm(`Delete “${selected.name}” and all its keyframes?${warning} Queued scheduled commands will be canceled. A command already running may still finish. This cannot be undone.`)) return;
  try {
    const result = await api(`/api/scripts/${selected.id}`, undefined, "DELETE");
    dirty = false;
    loadScript(null);
    await refresh();
    await refreshSolar();
    note(`Deleted “${result.name}” · ${result.canceled_commands} queued command(s) canceled`);
  } catch (error) {
    note("Delete response unavailable: " + error.message + ". Refresh the script list before retrying; deletion may have completed.", true);
  }
}

function handleBlockChange(target) {
  const index = Number(target.dataset.index);
  const field = target.dataset.field;
  const frame = frames[index];
  if (!frame || !field) return;
  const actionIndex = target.dataset.actionIndex;
  const item = actionIndex === undefined ? null : frame.actions[Number(actionIndex)];
  let rerender = false;
  if (field === "device_id") {
    frame.device_id = target.value;
    const action = actionsFor(frame.device_id)[0] || "power";
    frame.actions = [{action, kind: "independent", value: defaultValue(action, frame.device_id)}];
    rerender = true;
  } else if (field === "source") {
    frame.anchor = target.value === "solar" ? "sunrise" : "clock";
    frame.at_second = frame.anchor === "clock" ? 64800 : 86400;
    frame.offset_seconds = 0;
    rerender = true;
  } else if (field === "anchor") frame.anchor = target.value;
  else if (field === "clock") {
    try {frame.at_second = clockSeconds(target.value);}
    catch {frame.at_second = -1;}
  } else if (field === "offset") frame.offset_seconds = Math.round(Number(target.value) * 60);
  else if (field === "radius" || field === "unit") {
    const controls = target.closest(".random-window");
    const unit = controls.querySelector('[data-field="unit"]').value;
    const value = controls.querySelector('[data-field="radius"]').value;
    delete frame.randomize_hours;
    delete frame.randomize_minutes;
    frame["randomize_" + unit] = value === "" ? null : Number(value);
    rerender = field === "unit";
  }
  else if (field === "action" && item) {
    item.action = target.value;
    item.value = defaultValue(item.action, frame.device_id);
    if (item.action === "power") item.kind = "independent";
    rerender = true;
  } else if (field === "kind" && item) item.kind = target.value;
  else if (field === "power" && item) item.value = target.value === "true";
  else if (field === "number" && item) item.value = Number(target.value);
  else if (["hue", "saturation", "brightness"].includes(field) && item) item.value[field] = Number(target.value);
  if (rerender) renderBlocks();
  markDirty();
}

document.addEventListener("click", async event => {
  const target = event.target.closest("button");
  if (!target) return;
  if (target.dataset.remove !== undefined) {
    frames.splice(Number(target.dataset.remove), 1);
    renderBlocks(); markDirty();
  }
  if (target.dataset.duplicate !== undefined) {
    const index = Number(target.dataset.duplicate);
    try {duplicateFrame(index); renderBlocks(); markDirty();}
    catch (error) {note(error.message, true);}
  }
  if (target.dataset.addAction !== undefined) {
    const index = Number(target.dataset.addAction);
    const frame = frames[index];
    const next = actionsFor(frame.device_id).find(action =>
      !frame.actions.some(item => item.action === action));
    if (next) {
      frame.actions.push({action: next, kind: "independent", value: defaultValue(next, frame.device_id)});
      renderBlocks(); markDirty();
    }
  }
  if (target.dataset.removeAction !== undefined) {
    const [index, actionIndex] = target.dataset.removeAction.split(":").map(Number);
    if (frames[index]?.actions.length > 1) {
      frames[index].actions.splice(actionIndex, 1);
      renderBlocks(); markDirty();
    }
  }
  if (target.dataset.jump !== undefined) {
    byId("block-" + target.dataset.jump)?.scrollIntoView({behavior: "smooth", block: "center"});
  }
  if (target.dataset.command) {
    const card = target.closest("[data-device-card]");
    const action = target.dataset.command;
    try {
      let value;
      if (action === "on" || action === "off") value = action === "on";
      else {
        value = Number(card.querySelector('[data-manual="' + action + '"]').value);
        if (!Number.isInteger(value)) throw Error("Enter a whole number");
      }
      const result = await api("/api/commands", {
        device_id: card.dataset.deviceCard,
        action: action === "on" || action === "off" ? "power" : action,
        value
      });
      note("Queued command " + result.id);
      setTimeout(refresh, 1500);
    } catch (error) {
      note("Could not queue command: " + error.message, true);
    }
  }
});

byId("blocks").addEventListener("input", event => {
  if (event.target.tagName === "INPUT") handleBlockChange(event.target);
});
byId("blocks").addEventListener("change", event => {
  if (event.target.tagName === "SELECT") handleBlockChange(event.target);
});
byId("script-select").addEventListener("change", event => {
  if (dirty && !confirm("Discard unsaved script changes?")) {
    event.target.value = scriptId ?? "";
    return;
  }
  loadScript(scripts.find(script => script.id === Number(event.target.value)));
});
byId("new-script").addEventListener("click", () => {
  if (dirty && !confirm("Discard unsaved script changes?")) return;
  loadScript(null);
});
byId("save-script").addEventListener("click", saveScript);
byId("delete-script").addEventListener("click", deleteScript);
byId("add-clock").addEventListener("click", () => {
  try {frames.push(newFrame("clock")); renderBlocks(); markDirty();}
  catch (error) {note(error.message, true);}
});
byId("add-solar").addEventListener("click", () => {
  try {frames.push(newFrame("sunrise")); renderBlocks(); markDirty();}
  catch (error) {note(error.message, true);}
});
byId("resolve-location").addEventListener("click", () =>
  resolveLocation().catch(error => note(error.message, true)));
byId("plus-code").addEventListener("input", () => {
  resolvedCode = ""; resolvedInput = "";
  loadedLocation = null;
  byId("location-message").textContent = "Resolve this code to use solar blocks.";
  byId("location-message").className = "hint";
  markDirty();
});
byId("timezone-search").addEventListener("input", event => filterZones(event.target.value));
byId("timezone-select").addEventListener("change", markDirty);
for (const id of ["script-name", "script-enabled", "twilight", "script-mode"]) {
  byId(id).addEventListener("input", markDirty);
}
byId("device-scales").addEventListener("input", event => {
  const id = event.target.dataset.scale;
  if (!id) return;
  const value = Number(event.target.value);
  deviceSettings[id] = {brightness_scale: value};
  markDirty();
});
byId("preview-button").addEventListener("click", preview);
byId("refresh").addEventListener("click", () => {refresh(); refreshSolar();});
byId("json-details").addEventListener("toggle", syncJson);
window.addEventListener("beforeunload", event => {
  if (dirty) {event.preventDefault(); event.returnValue = "";}
});

async function start() {
  try {
    zones = await api("/api/timezones");
    setZone(zones.includes(browserZone) ? browserZone : "Etc/UTC");
    loadScript(null);
    await refresh();
    await refreshSolar();
  } catch (error) {
    note("Could not load editor: " + error.message, true);
  }
}
start();
setInterval(() => {refresh(); refreshSolar();}, 15000);
