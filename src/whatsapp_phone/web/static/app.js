(function () {
  const $ = (id) => document.getElementById(id);

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.detail || data.message || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  let qrTabActive = false;
  let waIsLinked = false;
  let qrTimer = null;
  let speedDialLoaded = false;
  let wifiOnlyMode = $("app-container")
    ? $("app-container").classList.contains("wifi-setup-only")
    : false;
  let currentWifi = { connected: !wifiOnlyMode, ap_mode: false, ssid: null, ip_address: null };
  let wifiApSsid = "WhatsAppPhone-Setup";
  let wifiApIp = "192.168.4.1";
  let wifiHostname = "whatsapp-phone";
  let consecutivePollFailures = 0;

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
    if (qrTabActive && !waIsLinked && currentWifi.connected) {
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

  function renderAtaStatus(handset, settings) {
    const handsetCard = $("card-handset");
    const registered = Boolean(handset.registered);
    const linkUp = Boolean(handset.ethernet_link_up);

    if (registered) {
      handsetCard.className = "stat-card ok";
      $("stat-handset").textContent = "Registered";
      $("stat-handset-sub").textContent = handset.ata_ip
        ? `${handset.ata_ip}${handset.codec ? " (" + handset.codec + ")" : ""}`
        : (handset.device_name || "Grandstream HT801 v2");
    } else if (linkUp) {
      handsetCard.className = "stat-card warn";
      $("stat-handset").textContent = "Ethernet Up";
      $("stat-handset-sub").textContent = handset.dhcp_lease_ip
        ? `DHCP ${handset.dhcp_lease_ip} (waiting SIP...)`
        : "Waiting for HT801 v2 DHCP/SIP...";
    } else {
      handsetCard.className = "stat-card bad";
      $("stat-handset").textContent = "Disconnected";
      $("stat-handset-sub").textContent = "Plug Ethernet into HT801 v2";
    }

    $("section-ata").classList.toggle("hidden", registered);

    const summary = $("ata-link-summary");
    if (summary) {
      if (registered) {
        summary.textContent = `Registered as ${handset.sip_user || "1001"} from ${handset.ata_ip || "unknown"}`;
      } else if (linkUp && handset.dhcp_lease_ip) {
        summary.textContent = `Ethernet link UP — HT801 v2 leased ${handset.dhcp_lease_ip}${handset.ata_mac ? " (" + handset.ata_mac + ")" : ""}. Waiting for SIP REGISTER...`;
      } else if (linkUp) {
        summary.textContent = "Ethernet link UP — waiting for HT801 v2 to request DHCP IP...";
      } else {
        summary.textContent = "Ethernet link DOWN — plug an Ethernet cable between Raspberry Pi and HT801 v2 NET port.";
      }
    }

    const advDetails = $("adv-ata-details");
    if (advDetails) {
      const parts = [
        `Ethernet: ${linkUp ? "UP" : "DOWN"}`,
        `SIP: ${registered ? "Registered" : "Not Registered"}`,
      ];
      if (handset.ata_ip) parts.push(`IP: ${handset.ata_ip}`);
      if (handset.ata_mac) parts.push(`MAC: ${handset.ata_mac}`);
      if (handset.user_agent) parts.push(`UA: ${handset.user_agent}`);
      if (handset.media_active) parts.push(`RTP: Active (${handset.codec || "G.711"})`);
      if (settings && typeof settings.ata_config_in_sync === "boolean") {
        parts.push(`Config: ${settings.ata_config_in_sync ? "In Sync" : "Pending Sync"}`);
      }
      advDetails.textContent = parts.join(" | ");
    }
  }

  function renderWifiStatus(wifi, settings) {
    const w = wifi || {};
    if (settings && settings.ap_ssid) wifiApSsid = settings.ap_ssid;
    if (settings && settings.ap_ip) wifiApIp = settings.ap_ip;
    if (settings && settings.hostname) wifiHostname = settings.hostname;
    currentWifi = {
      connected: Boolean(w.connected),
      ap_mode: Boolean(w.ap_mode),
      ssid: w.ssid || null,
      ip_address: w.ip_address || null,
    };

    const wifiCard = $("card-wifi");
    wifiCard.className = "stat-card " + (currentWifi.connected ? "ok" : "warn");
    $("stat-wifi").textContent = currentWifi.connected
      ? (currentWifi.ssid || "Connected")
      : (currentWifi.ap_mode ? "Setup Hotspot" : "Offline");
    $("stat-wifi-sub").textContent = currentWifi.ip_address || "Not connected";

    const box = $("wifi-current-box");
    if (box) {
      box.className = "wifi-current " + (
        currentWifi.connected ? "connected" : (currentWifi.ap_mode ? "ap" : "offline")
      );
      if (currentWifi.connected) {
        $("wifi-current-label").textContent = "Currently Connected";
        $("wifi-current-ssid").textContent = currentWifi.ssid || "Connected";
        $("wifi-current-ip").textContent = currentWifi.ip_address || "Connected";
      } else if (currentWifi.ap_mode) {
        $("wifi-current-label").textContent = "Setup Hotspot Active";
        $("wifi-current-ssid").textContent = currentWifi.ssid || wifiApSsid;
        $("wifi-current-ip").textContent =
          `${currentWifi.ip_address || wifiApIp} · Choose a home Wi-Fi network below`;
      } else {
        $("wifi-current-label").textContent = "Not Connected";
        $("wifi-current-ssid").textContent = "No Wi-Fi network";
        $("wifi-current-ip").textContent = "Connect to a Wi-Fi network below";
      }
      const forgetBtn = $("btn-wifi-forget");
      if (forgetBtn) forgetBtn.classList.toggle("hidden", !currentWifi.connected);
    }

    const isWifiOnly = !currentWifi.connected;
    wifiOnlyMode = isWifiOnly;
    const container = $("app-container");
    if (container) {
      container.classList.toggle("wifi-setup-only", isWifiOnly);
    }
    const hintConnected = $("wifi-hint-connected");
    if (hintConnected) hintConnected.classList.toggle("hidden", isWifiOnly);
    const hintSetup = $("wifi-hint-setup");
    if (hintSetup) hintSetup.classList.toggle("hidden", !isWifiOnly);

    if (isWifiOnly) {
      syncQrPolling();
    } else if (!speedDialLoaded) {
      loadSpeedDial();
    }
  }

  // Live Status Polling
  async function refreshStatus(forceRefresh = false) {
    try {
      const s = await api(forceRefresh ? "/api/status?refresh=true" : "/api/status");
      consecutivePollFailures = 0;
      const connWarn = $("connection-warn");
      if (connWarn) connWarn.classList.add("hidden");
      $("version-badge").textContent = "v" + s.version;

      renderWifiStatus(s.wifi || {}, s.settings || {});

      renderAtaStatus(s.handset || {}, s.settings || {});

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
      if (waIsLinked && $("wa-disconnect-msg") && $("wa-disconnect-msg").dataset.disconnected === "1") {
        $("wa-disconnect-msg").textContent = "";
        delete $("wa-disconnect-msg").dataset.disconnected;
      }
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

      const updLast = $("updater-last-status");
      if (updLast && s.updater && s.updater.status && s.updater.status !== "idle") {
        const msg = s.updater.message || s.updater.status;
        updLast.textContent = `Last update check (${s.updater.status}): ${msg}`;
      }
    } catch (_) {
      consecutivePollFailures += 1;
      const connWarn = $("connection-warn");
      if (connWarn && consecutivePollFailures >= 2) {
        connWarn.classList.remove("hidden");
      }
    }
  }

  $("btn-ata-refresh").addEventListener("click", async () => {
    const btn = $("btn-ata-refresh");
    btn.disabled = true;
    try {
      const res = await api("/api/ata/status");
      renderAtaStatus(res.handset || {});
    } catch (_) {
    } finally {
      btn.disabled = false;
    }
  });

  // Speed Dial
  async function loadSpeedDial() {
    try {
      const { entries } = await api("/api/speed-dial");
      speedDialLoaded = true;
      const list = $("speed-dial-list");
      list.innerHTML = "";
      if (!entries.length) {
        list.innerHTML = '<div class="hint">No speed dial shortcuts yet.</div>';
        return;
      }
      entries.forEach((e) => {
        const div = document.createElement("div");
        div.className = "list-item";

        const info = document.createElement("div");
        const pill = document.createElement("span");
        pill.className = "sd-key-pill";
        pill.textContent = String(e.key || "");

        const strong = document.createElement("strong");
        strong.textContent = " " + String(e.name || "");

        const phoneEl = document.createElement("div");
        phoneEl.className = "stat-sub";
        phoneEl.textContent = String(e.phone || "");

        info.appendChild(pill);
        info.appendChild(strong);
        info.appendChild(phoneEl);

        const delBtn = document.createElement("button");
        delBtn.className = "btn danger";
        delBtn.type = "button";
        delBtn.dataset.del = String(e.key || "");
        delBtn.textContent = "Remove";
        delBtn.addEventListener("click", async () => {
          await api("/api/speed-dial/" + encodeURIComponent(delBtn.dataset.del), { method: "DELETE" });
          loadSpeedDial();
        });

        div.appendChild(info);
        div.appendChild(delBtn);
        list.appendChild(div);
      });
    } catch (_) {}
  }

  $("speed-dial-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("sd-msg").textContent = "Saving...";
    try {
      const res = await api("/api/speed-dial", {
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
      const savedEntry = res && res.entry;
      $("sd-msg").textContent = savedEntry
        ? `Saved! Dial ${savedEntry.key} -> ${savedEntry.phone}`
        : "Saved!";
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

  // Disconnect linked WhatsApp account
  if ($("btn-wa-disconnect")) {
    $("btn-wa-disconnect").addEventListener("click", async () => {
      if (
        !confirm(
          "Disconnect the linked WhatsApp account? You will need to link a WhatsApp account again before making or receiving calls."
        )
      ) {
        return;
      }
      const btn = $("btn-wa-disconnect");
      const msgEl = $("wa-disconnect-msg");
      btn.disabled = true;
      msgEl.textContent = "Disconnecting WhatsApp account...";
      try {
        const res = await api("/api/whatsapp/disconnect", { method: "POST" });
        msgEl.textContent = res.message || "WhatsApp disconnected.";
        msgEl.dataset.disconnected = "1";
        await refreshStatus(true);
      } catch (err) {
        msgEl.textContent = err.message;
      } finally {
        btn.disabled = false;
      }
    });
  }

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
  async function forgetWifiNetwork(msgEl, triggerBtn, forgetAll = false) {
    const ssidLabel = forgetAll
      ? "ALL saved Wi-Fi networks"
      : (currentWifi.connected && currentWifi.ssid
          ? `"${currentWifi.ssid}"`
          : "the saved Wi-Fi network");
    const promptMsg =
      `Forget ${ssidLabel} and start the ${wifiApSsid} hotspot? ` +
      `You will disconnect from this page and need to join the ${wifiApSsid} Wi-Fi network.`;
    if (!confirm(promptMsg)) return;

    if (triggerBtn) triggerBtn.disabled = true;
    msgEl.textContent = `Forgetting ${ssidLabel} and starting setup hotspot...`;
    try {
      const res = await api("/api/wifi/forget", {
        method: "POST",
        body: JSON.stringify({ all: forgetAll }),
      });
      msgEl.textContent = res.message;
      const wifiMsgEl = $("wifi-msg");
      if (wifiMsgEl && wifiMsgEl !== msgEl) wifiMsgEl.textContent = res.message;
      if (res.wifi) renderWifiStatus(res.wifi);
      refreshStatus(true);
    } catch (err) {
      if (err && typeof err.status === "number") {
        msgEl.textContent = err.message;
      } else {
        // Dropping the current Wi-Fi to start the AP interrupts the in-flight HTTP response
        renderWifiStatus({
          connected: false,
          ap_mode: true,
          ssid: wifiApSsid,
          ip_address: wifiApIp,
        });
        const fallbackMsg =
          `Wi-Fi forgotten and setup hotspot started. Connect your phone or computer to '${wifiApSsid}' and open http://${wifiApIp}.`;
        msgEl.textContent = fallbackMsg;
        const wifiMsgEl = $("wifi-msg");
        if (wifiMsgEl && wifiMsgEl !== msgEl) wifiMsgEl.textContent = fallbackMsg;
      }
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  $("btn-wifi-forget").addEventListener("click", () => {
    forgetWifiNetwork($("wifi-msg"), $("btn-wifi-forget"), false);
  });

  $("btn-scan-wifi").addEventListener("click", async () => {
    $("wifi-msg").textContent = "Scanning Wi-Fi networks...";
    try {
      const { networks } = await api("/api/wifi/scan");
      const sel = $("wifi-select");
      sel.innerHTML = '<option value="">-- Choose a Wi-Fi network --</option>';
      networks.forEach((n) => {
        const opt = document.createElement("option");
        opt.value = n.ssid;
        const suffix = currentWifi.connected && currentWifi.ssid === n.ssid ? " — Connected" : "";
        opt.textContent = `${n.ssid} (${n.signal}% - ${n.security})${suffix}`;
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
    const targetSsid = $("wifi-ssid").value.trim();
    const wasAp = currentWifi.ap_mode || !currentWifi.connected;
    $("wifi-msg").textContent = `Connecting to "${targetSsid}" (may take up to 30 seconds)...`;
    try {
      const res = await api("/api/wifi/connect", {
        method: "POST",
        body: JSON.stringify({
          ssid: targetSsid,
          password: $("wifi-pass").value,
        }),
      });
      $("wifi-msg").textContent = res.message;
      refreshStatus(true);
    } catch (err) {
      if (err && typeof err.status === "number") {
        $("wifi-msg").textContent = err.message;
      } else if (wasAp) {
        // Switching off the setup hotspot disconnects this browser session as expected
        $("wifi-msg").textContent =
          `Switching to "${targetSsid}"! Reconnect your phone to "${targetSsid}" and open http://${wifiHostname}.local (if the password was wrong, "${wifiApSsid}" will reappear automatically in ~30 seconds).`;
      } else {
        $("wifi-msg").textContent =
          `Switching Wi-Fi to "${targetSsid}"... Reconnect to "${targetSsid}" and reload http://${wifiHostname}.local.`;
      }
    }
  });

  // Updates
  $("btn-check-update").addEventListener("click", async () => {
    $("update-msg").textContent = "Checking GitHub Releases...";
    try {
      const res = await api("/api/updates/check", { method: "POST" });
      if (!res.ok) {
        $("update-msg").textContent = res.message;
      } else if (res.blocklisted) {
        $("update-msg").textContent = `Version v${res.latest_version} is currently blocklisted after a previous rollback (running v${res.current_version}).`;
        $("btn-apply-update").classList.add("hidden");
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
      refreshStatus();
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
          rtp_codec: $("adv-codec").value,
          ata_interface: $("adv-ata-iface").value,
          ata_server_ip: $("adv-ata-ip").value,
          sip_port: Number($("adv-sip-port").value),
          sip_user: $("adv-sip-user").value,
          sip_password: $("adv-sip-pass").value,
          dial_plan: $("adv-dial-plan").value,
          no_key_timeout_sec: Number($("adv-no-key-timeout").value),
          smart_us_uk_ie_dialing: $("adv-smart-us-uk-ie").checked,
          options_interval_sec: Number($("adv-options-interval").value),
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

  $("btn-ata-resync").addEventListener("click", async () => {
    $("adv-conn-msg").textContent = "Sending SIP check-sync to HT801 v2...";
    try {
      const res = await api("/api/ata/resync", { method: "POST" });
      $("adv-conn-msg").textContent = res.message;
      refreshStatus();
    } catch (err) {
      $("adv-conn-msg").textContent = err.message;
    }
  });

  $("btn-ata-usb-cycle").addEventListener("click", async () => {
    if (!confirm("Power-cycle the Raspberry Pi USB-A ports for 3 seconds to reboot the HT801 v2?")) {
      return;
    }
    $("adv-conn-msg").textContent = "Power-cycling HT801 v2 via Pi USB ports...";
    try {
      const res = await api("/api/ata/usb-power-cycle", { method: "POST" });
      $("adv-conn-msg").textContent = res.message;
    } catch (err) {
      $("adv-conn-msg").textContent = err.message;
    }
  });

  $("btn-forget-wifi").addEventListener("click", () => {
    forgetWifiNetwork($("adv-conn-msg"), $("btn-forget-wifi"), true);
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
  if (!wifiOnlyMode) loadSpeedDial();
  setInterval(refreshStatus, 3000);
})();
