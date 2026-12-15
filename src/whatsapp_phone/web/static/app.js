(function () {
  const $ = (id) => document.getElementById(id);

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || data.message || `HTTP ${res.status}`);
    return data;
  }

  let qrTabActive = false;
  let waIsLinked = false;
  let qrTimer = null;

  function loadQrNow() {
    if (waIsLinked) return;
    const img = $("qr-img");
    $("qr-msg").textContent = "Loading live QR code (auto-refreshes every 10s)...";
    img.onload = () => {
      img.classList.remove("hidden");
      $("qr-msg").textContent = "Scan with WhatsApp -> Linked Devices -> Link a Device (auto-refreshes every 10s)";
    };
    img.onerror = () => {
      img.classList.add("hidden");
      $("qr-msg").textContent = "Waiting for QR code from WhatsApp Web...";
    };
    img.src = "/api/whatsapp/qr.png?t=" + Date.now();
  }

  function syncQrPolling() {
    if (qrTabActive && !waIsLinked) {
      loadQrNow();
      if (!qrTimer) qrTimer = setInterval(loadQrNow, 10000);
    } else if (qrTimer) {
      clearInterval(qrTimer);
      qrTimer = null;
    }
  }

  // Tabs
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $("tab-" + btn.dataset.tab).classList.add("active");
      qrTabActive = btn.dataset.tab === "qr-code";
      syncQrPolling();
    });
  });

  // Live Status Polling
  async function refreshStatus() {
    try {
      const s = await api("/api/status");
      $("version-badge").textContent = "v" + s.version;

      const wifiCard = $("card-wifi");
      wifiCard.className = "stat-card " + (s.wifi.connected ? "ok" : "warn");
      $("stat-wifi").textContent = s.wifi.connected
        ? (s.wifi.ssid || "Connected")
        : (s.wifi.ap_mode ? "Setup Hotspot" : "Offline");
      $("stat-wifi-sub").textContent = s.wifi.ip_address || "Not connected";

      const handsetCard = $("card-handset");
      handsetCard.className = "stat-card " + (s.handset.connected ? "ok" : "bad");
      $("stat-handset").textContent = s.handset.connected ? "Connected" : "Disconnected";
      $("stat-handset-sub").textContent = s.handset.device_name || "Waiting for Cell2Jack";

      const waCard = $("card-wa");
      const linkState = s.whatsapp.link_state || "disconnected";
      waIsLinked = Boolean(s.whatsapp.linked);
      const waNeedsLink = linkState === "needs_link";
      waCard.className = "stat-card " + (waIsLinked ? "ok" : "warn");
      $("stat-wa").textContent = waIsLinked
        ? "Linked & Ready"
        : (waNeedsLink ? "Needs Linking" : "Connecting...");
      $("stat-wa-sub").textContent = s.call.state === "idle"
        ? (waIsLinked
            ? "Ready"
            : (waNeedsLink
                ? "Ready to link"
                : (s.whatsapp.cdp_connected ? "Loading saved WhatsApp session..." : "Browser starting...")))
        : ("Call: " + s.call.state + (s.call.peer_name ? " (" + s.call.peer_name + ")" : ""));

      $("wa-linked-banner").classList.toggle("hidden", !waIsLinked);
      $("wa-link-controls").classList.toggle("hidden", !waNeedsLink);
      if (!waNeedsLink) syncQrPolling();

      const warns = s.whatsapp.selector_warnings || [];
      const warnBox = $("wa-selector-warn");
      if (warns.length) {
        warnBox.textContent = "WhatsApp UI warning: " + warns.join("; ");
        warnBox.classList.remove("hidden");
      } else {
        warnBox.classList.add("hidden");
      }
      if ($("adv-sel-source")) $("adv-sel-source").textContent = s.whatsapp.selector_source || "bundled";
    } catch (_) {}
  }

  // Bluetooth Cell2Jack Pairing (Main card hidden once paired; Forget lives in Advanced drawer)
  function renderBtDevices(devices, hasPairedFlag) {
    const pairedDevices = devices.filter((d) => d.paired);
    const hasPaired = typeof hasPairedFlag === "boolean" ? hasPairedFlag : pairedDevices.length > 0;

    // Hide pairing section completely when already paired
    $("section-bluetooth").classList.toggle("hidden", hasPaired);

    // Main pairing card: only show unpaired / discoverable devices to Pair & Connect
    const list = $("bt-device-list");
    list.innerHTML = "";
    const candidates = devices.filter((d) => !d.paired);
    if (!hasPaired) {
      if (!candidates.length) {
        list.innerHTML = '<div class="hint">Put Cell2Jack in pairing mode and tap Scan for Cell2Jack.</div>';
      } else {
        candidates.forEach((d) => {
          const div = document.createElement("div");
          div.className = "list-item";
          const badge = d.is_cell2jack ? "Cell2Jack Found" : "Nearby";
          const rssiText = d.rssi !== null && d.rssi !== undefined ? ` (${d.rssi} dBm)` : "";
          div.innerHTML = `
            <div>
              <span class="sd-key-pill">${badge}</span>
              <strong>${d.name}</strong>
              <div class="stat-sub">${d.address}${rssiText}</div>
            </div>
            <button class="btn primary" data-bt-pair="${d.address}">Pair &amp; Connect</button>
          `;
          list.appendChild(div);
        });
      }
    }

    // Advanced drawer: show paired devices with Forget button only
    const advList = $("adv-bt-paired-list");
    if (advList) {
      advList.innerHTML = "";
      if (!pairedDevices.length) {
        advList.innerHTML = '<div class="hint">No Bluetooth adapter currently paired.</div>';
      } else {
        pairedDevices.forEach((d) => {
          const div = document.createElement("div");
          div.className = "list-item";
          const stateText = d.connected ? "Connected" : "Paired (idle)";
          div.innerHTML = `
            <div>
              <span class="sd-key-pill">${stateText}</span>
              <strong>${d.name}</strong>
              <div class="stat-sub">${d.address}</div>
            </div>
            <button class="btn danger" data-bt-forget="${d.address}">Forget Bluetooth</button>
          `;
          advList.appendChild(div);
        });
      }
    }

    list.querySelectorAll("[data-bt-pair]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const addr = btn.dataset.btPair;
        $("bt-msg").textContent = `Pairing and connecting to ${addr} (up to 25s)...`;
        try {
          const res = await api("/api/bluetooth/pair", {
            method: "POST",
            body: JSON.stringify({ address: addr }),
          });
          $("bt-msg").textContent = res.message;
          await loadBtDevices();
          refreshStatus();
        } catch (err) {
          $("bt-msg").textContent = err.message;
        }
      });
    });

    if (advList) {
      advList.querySelectorAll("[data-bt-forget]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const addr = btn.dataset.btForget;
          if (!confirm(`Forget paired Bluetooth device ${addr}? You will need to pair it again.`)) {
            return;
          }
          $("adv-conn-msg").textContent = `Forgetting ${addr}...`;
          try {
            const res = await api("/api/bluetooth/" + encodeURIComponent(addr), { method: "DELETE" });
            $("adv-conn-msg").textContent = res.message;
            await loadBtDevices();
            refreshStatus();
          } catch (err) {
            $("adv-conn-msg").textContent = err.message;
          }
        });
      });
    }
  }

  async function loadBtDevices() {
    try {
      const res = await api("/api/bluetooth/devices");
      renderBtDevices(res.devices || [], res.has_paired);
    } catch (_) {}
  }

  $("btn-bt-scan").addEventListener("click", async () => {
    const btn = $("btn-bt-scan");
    btn.disabled = true;
    $("bt-msg").textContent = "Scanning for nearby Bluetooth adapters (8 seconds)...";
    try {
      const res = await api("/api/bluetooth/scan", {
        method: "POST",
        body: JSON.stringify({ duration_sec: 8 }),
      });
      const devices = res.devices || [];
      renderBtDevices(devices, res.has_paired);
      const foundC2J = devices.filter((d) => !d.paired && d.is_cell2jack).length;
      $("bt-msg").textContent = foundC2J
        ? `Found ${foundC2J} Cell2Jack adapter(s)! Tap Pair & Connect below.`
        : `Scan complete (${devices.filter((d) => !d.paired).length} device(s) found).`;
    } catch (err) {
      $("bt-msg").textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  });

  // Speed Dial
  async function loadSpeedDial() {
    try {
      const { entries } = await api("/api/speed-dial");
      const list = $("speed-dial-list");
      list.innerHTML = "";
      if (!entries.length) {
        list.innerHTML = '<div class="hint">No speed dial shortcuts yet.</div>';
        return;
      }
      entries.forEach((e) => {
        const div = document.createElement("div");
        div.className = "list-item";
        div.innerHTML = `
          <div>
            <span class="sd-key-pill">${e.key}</span>
            <strong>${e.name}</strong>
            <div class="stat-sub">${e.phone}</div>
          </div>
          <button class="btn danger" data-del="${e.key}">Remove</button>
        `;
        list.appendChild(div);
      });
      list.querySelectorAll("[data-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await api("/api/speed-dial/" + encodeURIComponent(btn.dataset.del), { method: "DELETE" });
          loadSpeedDial();
        });
      });
    } catch (_) {}
  }

  $("speed-dial-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("sd-msg").textContent = "Saving...";
    try {
      await api("/api/speed-dial", {
        method: "POST",
        body: JSON.stringify({
          key: $("sd-key").value,
          name: $("sd-name").value,
          phone: $("sd-phone").value,
        }),
      });
      $("sd-key").value = "";
      $("sd-name").value = "";
      $("sd-phone").value = "";
      $("sd-msg").textContent = "Saved!";
      loadSpeedDial();
    } catch (err) {
      $("sd-msg").textContent = err.message;
    }
  });

  // WhatsApp 8-char Pairing Code
  $("pair-code-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const box = $("pair-code-result");
    box.classList.remove("hidden");
    box.textContent = "Requesting code...";
    try {
      const res = await api("/api/whatsapp/pair-code", {
        method: "POST",
        body: JSON.stringify({ phone: $("pair-phone").value }),
      });
      box.textContent = res.code;
    } catch (err) {
      box.textContent = err.message;
    }
  });

  // WhatsApp QR Code (manual refresh trigger)
  $("btn-refresh-qr").addEventListener("click", loadQrNow);

  // Country code & Audio
  $("country-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/settings/country-code", {
        method: "POST",
        body: JSON.stringify({ default_country_code: $("country-code").value }),
      });
      $("country-code").value = res.default_country_code;
      $("audio-msg").textContent = "Default country code saved: " + res.default_country_code;
    } catch (err) {
      $("audio-msg").textContent = err.message;
    }
  });

  async function saveAudio() {
    const spk = Number($("speaker-volume").value) / 100;
    const mic = Number($("mic-gain").value) / 100;
    $("vol-val").textContent = $("speaker-volume").value + "%";
    $("mic-val").textContent = $("mic-gain").value + "%";
    try {
      await api("/api/settings/audio", {
        method: "POST",
        body: JSON.stringify({ speaker_volume: spk, mic_gain: mic }),
      });
    } catch (_) {}
  }
  $("speaker-volume").addEventListener("change", saveAudio);
  $("mic-gain").addEventListener("change", saveAudio);
  $("speaker-volume").addEventListener("input", () => { $("vol-val").textContent = $("speaker-volume").value + "%"; });
  $("mic-gain").addEventListener("input", () => { $("mic-val").textContent = $("mic-gain").value + "%"; });

  $("btn-test-ring").addEventListener("click", async () => {
    $("audio-msg").textContent = "Ringing handset...";
    try {
      const res = await api("/api/handset/test-ring", { method: "POST" });
      $("audio-msg").textContent = res.message;
    } catch (err) {
      $("audio-msg").textContent = err.message;
    }
  });

  // Wi-Fi
  $("btn-scan-wifi").addEventListener("click", async () => {
    $("wifi-msg").textContent = "Scanning Wi-Fi networks...";
    try {
      const { networks } = await api("/api/wifi/scan");
      const sel = $("wifi-select");
      sel.innerHTML = '<option value="">-- Choose a Wi-Fi network --</option>';
      networks.forEach((n) => {
        const opt = document.createElement("option");
        opt.value = n.ssid;
        opt.textContent = `${n.ssid} (${n.signal}% - ${n.security})`;
        sel.appendChild(opt);
      });
      $("wifi-msg").textContent = `Found ${networks.length} network(s).`;
    } catch (err) {
      $("wifi-msg").textContent = err.message;
    }
  });

  $("wifi-select").addEventListener("change", (e) => {
    if (e.target.value) $("wifi-ssid").value = e.target.value;
  });

  $("wifi-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("wifi-msg").textContent = "Connecting (may take up to 30 seconds)...";
    try {
      const res = await api("/api/wifi/connect", {
        method: "POST",
        body: JSON.stringify({
          ssid: $("wifi-ssid").value,
          password: $("wifi-pass").value,
        }),
      });
      $("wifi-msg").textContent = res.message;
      refreshStatus();
    } catch (err) {
      $("wifi-msg").textContent = err.message;
    }
  });

  // Updates
  $("btn-check-update").addEventListener("click", async () => {
    $("update-msg").textContent = "Checking GitHub Releases...";
    try {
      const res = await api("/api/updates/check", { method: "POST" });
      if (!res.ok) {
        $("update-msg").textContent = res.message;
      } else if (res.update_available) {
        $("update-msg").textContent = `New version v${res.latest_version} available (current: v${res.current_version}).`;
        $("btn-apply-update").classList.remove("hidden");
      } else {
        $("update-msg").textContent = `Up to date (v${res.current_version}).`;
        $("btn-apply-update").classList.add("hidden");
      }
    } catch (err) {
      $("update-msg").textContent = err.message;
    }
  });

  $("btn-apply-update").addEventListener("click", async () => {
    $("update-msg").textContent = "Scheduling update...";
    try {
      const res = await api("/api/updates/apply", { method: "POST" });
      $("update-msg").textContent = res.message;
    } catch (err) {
      $("update-msg").textContent = err.message;
    }
  });

  // Collapsed Advanced Configuration
  async function loadSelectorsEditor() {
    try {
      const res = await api("/api/advanced/selectors");
      $("adv-sel-source").textContent = res.source;
      $("adv-selectors-json").value = JSON.stringify(res.selectors, null, 2);
    } catch (err) {
      $("adv-sel-msg").textContent = err.message;
    }
  }

  $("advanced-drawer").addEventListener("toggle", () => {
    if ($("advanced-drawer").open) {
      loadBtDevices();
      if (!$("adv-selectors-json").value) loadSelectorsEditor();
    }
  });

  $("advanced-config-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("adv-config-msg").textContent = "Saving...";
    try {
      await api("/api/advanced/config", {
        method: "POST",
        body: JSON.stringify({
          sco_codec: $("adv-codec").value,
          device_name_prefix: $("adv-bt-prefix").value,
          paired_address: $("adv-bt-mac").value || null,
          ring_cadence_sec: Number($("adv-ring-cadence").value),
          reconnect_interval_sec: Number($("adv-bt-reconnect").value),
          github_repo: $("adv-github-repo").value,
          check_hour_local: Number($("adv-check-hour").value),
          auto_update_enabled: $("adv-auto-update").checked,
          auto_upgrade_chromium: $("adv-auto-chromium").checked,
        }),
      });
      $("adv-config-msg").textContent = "Advanced settings saved.";
      refreshStatus();
    } catch (err) {
      $("adv-config-msg").textContent = err.message;
    }
  });

  $("btn-reload-wa").addEventListener("click", async () => {
    $("adv-config-msg").textContent = "Reloading WhatsApp Web...";
    try {
      const res = await api("/api/advanced/reload-whatsapp", { method: "POST" });
      $("adv-config-msg").textContent = res.message;
    } catch (err) {
      $("adv-config-msg").textContent = err.message;
    }
  });

  $("btn-restart-service").addEventListener("click", async () => {
    if (!confirm("Restart the WhatsApp Phone service?")) return;
    $("adv-config-msg").textContent = "Restarting phone service...";
    try {
      const res = await api("/api/advanced/restart-service", { method: "POST" });
      $("adv-config-msg").textContent = res.message;
    } catch (err) {
      $("adv-config-msg").textContent = err.message;
    }
  });

  $("btn-restart-browser").addEventListener("click", async () => {
    if (!confirm("Restart the audio stack, WhatsApp browser, and phone service?")) return;
    $("adv-config-msg").textContent = "Restarting audio & browser...";
    try {
      const res = await api("/api/advanced/restart-browser", { method: "POST" });
      $("adv-config-msg").textContent = res.message;
    } catch (err) {
      $("adv-config-msg").textContent = err.message;
    }
  });

  $("btn-reboot-pi").addEventListener("click", async () => {
    if (!confirm("Reboot the entire Raspberry Pi? It will be back online in ~30 seconds.")) return;
    $("adv-config-msg").textContent = "Rebooting device...";
    try {
      const res = await api("/api/advanced/reboot", { method: "POST" });
      $("adv-config-msg").textContent = res.message;
    } catch (err) {
      $("adv-config-msg").textContent = err.message;
    }
  });

  $("btn-clear-blocklist").addEventListener("click", async () => {
    try {
      const res = await api("/api/advanced/blocklist", { method: "DELETE" });
      $("adv-config-msg").textContent = res.message;
    } catch (err) {
      $("adv-config-msg").textContent = err.message;
    }
  });

  $("btn-forget-wifi").addEventListener("click", async () => {
    if (!confirm("Forget saved Wi-Fi and start the WhatsAppPhone-Setup hotspot? You will disconnect from this page and need to join WhatsAppPhone-Setup Wi-Fi.")) {
      return;
    }
    $("adv-conn-msg").textContent = "Forgetting saved Wi-Fi and starting setup hotspot...";
    try {
      const res = await api("/api/wifi/forget", { method: "POST" });
      $("adv-conn-msg").textContent = res.message;
    } catch (err) {
      $("adv-conn-msg").textContent = err.message;
    }
  });

  $("btn-load-selectors").addEventListener("click", loadSelectorsEditor);

  $("btn-save-selectors").addEventListener("click", async () => {
    $("adv-sel-msg").textContent = "Validating and applying...";
    try {
      const parsed = JSON.parse($("adv-selectors-json").value);
      const res = await api("/api/advanced/selectors", {
        method: "POST",
        body: JSON.stringify({ selectors: parsed }),
      });
      $("adv-sel-source").textContent = res.source;
      $("adv-sel-msg").textContent = res.message;
    } catch (err) {
      $("adv-sel-msg").textContent = "Error: " + err.message;
    }
  });

  $("btn-reset-selectors").addEventListener("click", async () => {
    try {
      const res = await api("/api/advanced/selectors", { method: "DELETE" });
      $("adv-sel-source").textContent = res.source;
      $("adv-selectors-json").value = JSON.stringify(res.selectors, null, 2);
      $("adv-sel-msg").textContent = res.message;
    } catch (err) {
      $("adv-sel-msg").textContent = err.message;
    }
  });

  refreshStatus();
  loadBtDevices();
  loadSpeedDial();
  setInterval(refreshStatus, 3000);
})();
