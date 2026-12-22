"use strict";

const list = document.getElementById("device-list");
const status = document.getElementById("status");
const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char => ({
  "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
})[char]);

async function request(path, body) {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST", redirect: "manual",
    headers: body === undefined ? {} : {"Content-Type":"application/json"},
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (response.type === "opaqueredirect" || response.status === 401) {
    location.assign("/");
    throw Error("Sign-in expired");
  }
  if (!(response.headers.get("Content-Type") || "").includes("application/json")) {
    throw Error("Unexpected server response");
  }
  const data = await response.json();
  if (!response.ok) throw Error(data.error || "Request failed");
  return data;
}

function condition(device) {
  if (!device.enabled) return "Disabled · no polling or commands";
  if (device.last_error === "identity_mismatch")
    return "MAC mismatch at this IP. Check its DHCP lease and update the address.";
  if (device.last_error === "AuthenticationError")
    return "Device responded but rejected local authentication. Check account and third-party compatibility.";
  if (device.last_error)
    return `Last read failed (${device.last_error}). Check the DHCP lease for this MAC and verify the device is online.`;
  return device.observed_at ? `Last successful read: ${device.observed_at}` : "Waiting for first read";
}

const restarts = document.getElementById("restarts");
const feedback = document.getElementById("restart-result");
let refreshTimer;

function recoveryOptions(device, devices) {
  if (!["hs103", "kp115", "p100"].includes(device.adapter)) return "";
  const settings = device.recovery_settings;
  const options = devices.filter(d => d.adapter === "skylora").map(d =>
    `<option value="${escapeHtml(d.id)}" ${settings?.target === d.id ? "selected" : ""}>${escapeHtml(d.name)}</option>`).join("");
  return `<label class="toggle"><input type="checkbox" name="reserved" ${settings ? "checked" : ""} ${device.mac ? "" : "disabled"}> Recovery device</label>
    <small>${device.mac ? "Reserves this plug for restarts and removes it from scripts and direct controls." : "Record the plug MAC before reserving it."}</small>
    <div class="recovery-options" ${settings ? "" : "hidden"}>
      <label>Powers<select name="target"><option value="">Other equipment</option>${options}</select></label>
      <label ${settings?.target ? "hidden" : ""}>Equipment name<input name="equipment" maxlength="128" value="${escapeHtml(settings?.equipment || device.name)}"></label>
      <label class="toggle" ${settings?.target ? "" : "hidden"}><input type="checkbox" name="automatic" ${settings?.automatic ? "checked" : ""}> Restart after 3 failed polls (5 seconds off)</label>
    </div>`;
}

list.addEventListener("change", event => {
  const form = event.target.form;
  if (!form?.elements.reserved) return;
  form.querySelector(".recovery-options").hidden = !form.elements.reserved.checked;
  const linked = Boolean(form.elements.target.value);
  form.elements.equipment.parentElement.hidden = linked;
  form.elements.automatic.parentElement.hidden = !linked;
});

function renderRecovery(devices) {
  clearTimeout(refreshTimer);
  const targets = devices.filter(d => d.recovery);
  document.getElementById("recovery-section").hidden = !targets.length;
  restarts.innerHTML = targets.map(device => {
    const r = device.recovery;
    const name = r.equipment || device.name;
    const messages = {
      idle: "Ready", requested: "Checking supply power…",
      restore: r.remaining ? `Power off confirmed · ${r.remaining}s remaining` : "Restoring power…",
      waiting: "Power restored. Waiting for the light to respond…",
      schedule: "Light online. Checking schedule…",
      reconnected: "Light online. Schedule checked. See command history for results.",
      power_on: "Plug power restored. Check the equipment is ready.",
      power_unknown: "Unable to verify power. Check the plug and retry restoring power.",
      timeout: "Power restored. The light did not respond within two minutes.",
      off_unconfirmed: "Could not confirm off. Supply is on. Restart unverified.",
      already_off: "Plug was already off. No changes made.",
      unreachable: "Could not verify the plug. Check its address and connection.",
      storage_error: "Could not save recovery state. No changes made."
    };
    const disabled = !r.available || r.busy ? "disabled" : "";
    return `<article class="card" data-id="${escapeHtml(device.id)}" data-switch="${escapeHtml(r.switch_id)}" data-name="${escapeHtml(name)}">
      <h2>Restart ${escapeHtml(name)}</h2><small>Via ${escapeHtml(r.switch)} · ${r.automatic ? "Automatic recovery on" : "Manual only"}</small>
      <p>${!r.available ? "Enable the device and its plug first." : messages[r.phase] || "Check status"}</p>
      <div class="card-actions">${r.phase === "power_unknown" ?
        `<button data-mode="restore" ${disabled}>Restore power only</button>` :
        `<button data-mode="restart" ${disabled}>Restart · 5s off</button>
         <button class="reset" data-mode="hard_reset" ${disabled}>Hard reset · 60s off</button>`}</div>
    </article>`;
  }).join("");
  if (targets.some(d => d.recovery.busy)) {
    refreshTimer = setTimeout(refreshRecovery, 1000);
  }
}

async function refreshRecovery() {
  try {
    renderRecovery(await request("/api/devices"));
  } catch (error) {
    feedback.textContent = "Status unavailable. Reload to check before retrying. " + error.message;
  }
}

restarts.addEventListener("click", async event => {
  const button = event.target.closest("[data-mode]");
  if (!button) return;
  const {id, switch: switch_id, name} = button.closest("[data-id]").dataset;
  const mode = button.dataset.mode;
  const prompt = mode === "restore" ? `Restore power to ${name}?` :
    `Interrupt power to ${name} for ${mode === "restart" ? 5 : 60} seconds? Make sure the equipment is idle.`;
  if (!window.confirm(prompt)) return;
  for (const b of button.parentElement.querySelectorAll("button")) b.disabled = true;
  feedback.textContent = "";
  try {
    await request(`/api/devices/${encodeURIComponent(id)}/restart`, {confirm:id, switch_id, mode});
  } catch (error) {
    feedback.textContent = error.message;
  }
  await refreshRecovery();
});

function render(devices) {
  renderRecovery(devices);
  const warnings = devices.filter(device => device.enabled && device.last_error).length;
  status.textContent = `${devices.length} device${devices.length === 1 ? "" : "s"} · ${warnings} read alert${warnings === 1 ? "" : "s"}`;
  status.classList.toggle("warning", warnings > 0);
  list.innerHTML = devices.map(device => `<section class="card" data-id="${escapeHtml(device.id)}">
    <h2>${escapeHtml(device.name)}</h2>
    <small>${escapeHtml(device.id)} · ${escapeHtml(device.adapter)}</small>
    <p>MAC: <strong>${escapeHtml(device.mac || "Not recorded")}</strong></p>
    <p class="${device.enabled && device.last_error ? "warning" : "good"}">${escapeHtml(condition(device))}</p>
    <form class="fields">
      <label>Name<input name="name" maxlength="128" required value="${escapeHtml(device.name)}"></label>
      <label>IP address<input name="host" required value="${escapeHtml(device.host)}" spellcheck="false" autocomplete="off"></label>
      <label class="toggle"><input type="checkbox" name="enabled" ${device.enabled ? "checked" : ""}> Enable polling and control</label>
      ${recoveryOptions(device, devices)}
      <div class="card-actions"><button type="submit">Save device</button><small class="result" role="status"></small></div>
    </form>
    ${device.adapter === "p135" ? `<form class="fields matter-fields">
      <label>Matter setup code<input name="matter_code" type="password" maxlength="128" autocomplete="off" spellcheck="false" placeholder="11 or 21 digits, or MT: QR payload"></label>
      <small>${device.matter_code_saved ? "Code saved securely" : "No code saved"}. Saving a code does not pair or enable this device. Codes generated in the Tapo app for another controller may expire after 15 minutes.</small>
      <div class="card-actions"><button type="submit">Save Matter code</button>${device.matter_code_saved ? '<button type="button" class="clear-matter">Remove code</button>' : ""}<small class="result" role="status"></small></div>
    </form>` : ""}
  </section>`).join("");
}

list.addEventListener("submit", async event => {
  if (!(event.target instanceof HTMLFormElement)) return;
  event.preventDefault();
  const card = event.target.closest("[data-id]");
  const button = event.target.querySelector("button[type=submit]");
  const result = event.target.querySelector(".result");
  button.disabled = true;
  result.textContent = "Saving…";
  try {
    if (event.target.classList.contains("matter-fields")) {
      const code = String(new FormData(event.target).get("matter_code") || "").trim();
      if (!code) throw Error("Enter a Matter setup code");
      await request(`/api/devices/${encodeURIComponent(card.dataset.id)}/matter-code`, {code});
      render(await request("/api/devices"));
      return;
    }
    const form = new FormData(event.target);
    const recovery = form.has("reserved") ? (form.get("target")
      ? {target:form.get("target"), automatic:form.has("automatic")}
      : {equipment:String(form.get("equipment")).trim()}) : null;
    await request(`/api/devices/${encodeURIComponent(card.dataset.id)}`, {
      name: String(form.get("name") || "").trim(), host: String(form.get("host") || "").trim(),
      enabled: form.has("enabled"), recovery
    });
    render(await request("/api/devices"));
  } catch (error) {
    result.textContent = error.message;
    result.className = "result warning";
    button.disabled = false;
  }
});

list.addEventListener("click", async event => {
  if (!event.target.matches(".clear-matter")) return;
  const card = event.target.closest("[data-id]");
  const button = event.target;
  button.disabled = true;
  try {
    await request(`/api/devices/${encodeURIComponent(card.dataset.id)}/matter-code`, {code: null});
    render(await request("/api/devices"));
  } catch (error) {
    const result = card.querySelector(".matter-fields .result");
    result.textContent = error.message;
    result.className = "result warning";
    button.disabled = false;
  }
});

request("/api/devices").then(render).catch(error => {
  status.textContent = error.message;
  status.classList.add("warning");
});
