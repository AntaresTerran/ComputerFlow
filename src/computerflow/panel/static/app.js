(() => {
  "use strict";

  const state = {
    csrfToken: null,
    ws: null,
    config: null,
    status: null,
  };

  const $ = (id) => document.getElementById(id);

  function showToast(text, kind = "ok") {
    const el = $("toast");
    el.textContent = text;
    el.className = `alert ${kind}`;
    setTimeout(() => {
      if (el.textContent === text) el.className = "alert hidden";
    }, 4500);
  }

  async function api(path, options = {}) {
    const method = options.method || "GET";
    const headers = Object.assign({}, options.headers || {});
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (method !== "GET" && state.csrfToken) {
      headers["X-ComputerFlow-CSRF"] = state.csrfToken;
    }
    const resp = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: options.json !== undefined ? JSON.stringify(options.json) : undefined,
    });
    const contentType = resp.headers.get("content-type") || "";
    const data = contentType.includes("application/json") ? await resp.json() : null;
    if (!resp.ok) {
      throw new Error((data && data.error) || `HTTP ${resp.status}`);
    }
    return data;
  }

  function setView(name) {
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === name);
    });
    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `view-${name}`);
    });
    if (name === "setup") loadSetup();
    if (name === "settings") loadSettings();
    if (name === "history") loadHistoryAndSnapshots();
    if (name === "profiles") loadProfilesAndPrivacy();
  }

  function renderStatus(s) {
    state.status = s;
    $("version-badge").textContent = s.version || "0.0.4";
    $("profile-badge").textContent = s.profile || "default";
    $("status-state").textContent = s.state_label || "–";
    $("status-voice").textContent = s.voice_active
      ? (s.paused ? "Pausiert" : s.voice_ready === false ? "Startet…" : "Aktiv")
      : "Aus (nur Panel)";
    $("status-practice").textContent = s.practice_mode ? "Aktiv (F6/Panel)" : "Aus";
    const srv = s.server || {};
    $("status-server").textContent = srv.running === true
      ? `Läuft (${srv.acceleration || "aktiv"}) auf ${srv.endpoint}`
      : srv.managed === false
        ? `Extern (${srv.endpoint})`
        : "Gestoppt";

    const hw = s.hardware || {};
    const devLabel = hw.effective_device ? `${hw.effective_device.name} (${hw.effective_device.id})` : "CPU";
    $("status-hardware").textContent = `${hw.effective_acceleration || "cpu"} · ${devLabel} · ${hw.effective_quantization || "Q4_K_M"}`;

    $("pause-btn").textContent = s.paused ? "Fortsetzen" : "Pausieren";
    $("pause-btn").disabled = !s.voice_active;

    const voiceBanner = $("voice-inactive-banner");
    const bannerStartBtn = $("banner-voice-start-btn");
    const voiceToggleBtn = $("voice-toggle-btn");
    if (!s.voice_active) {
      voiceBanner.classList.remove("hidden");
      bannerStartBtn.classList.toggle("hidden", !s.can_start_voice);
    } else {
      voiceBanner.classList.add("hidden");
      bannerStartBtn.classList.add("hidden");
    }
    if (s.voice_active && s.can_stop_voice) {
      voiceToggleBtn.textContent = "Spracheingabe stoppen";
      voiceToggleBtn.classList.remove("hidden", "primary");
    } else if (!s.voice_active && s.can_start_voice) {
      voiceToggleBtn.textContent = "Spracheingabe starten";
      voiceToggleBtn.classList.remove("hidden");
      voiceToggleBtn.classList.add("primary");
    } else {
      voiceToggleBtn.classList.add("hidden");
    }
    $("setup-done-badge").textContent = s.setup_completed ? "Abgeschlossen" : "Offen";
    $("setup-done-badge").className = s.setup_completed ? "badge ok" : "badge warn";

    const fb = $("cpu-fallback-banner");
    if (hw.cpu_fallback_active && hw.cpu_fallback_reason) {
      fb.textContent = `Sichtbarer CPU-Fallback: ${hw.cpu_fallback_reason}`;
      fb.classList.remove("hidden");
    } else {
      fb.classList.add("hidden");
    }

    const banner = $("confirmation-banner");
    if (s.pending_confirmation) {
      $("confirm-mode").textContent = `${s.pending_confirmation.mode} (${s.pending_confirmation.expires_in_seconds}s)`;
      $("confirm-desc").textContent = s.pending_confirmation.description;
      banner.dataset.token = s.pending_confirmation.token;
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
      delete banner.dataset.token;
    }
  }

  function connectWebSocket() {
    if (state.ws) {
      try { state.ws.close(); } catch (_) {}
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;
    ws.onopen = () => {
      $("ws-indicator").textContent = "Live";
      $("ws-indicator").className = "badge ok";
    };
    ws.onclose = () => {
      $("ws-indicator").textContent = "Getrennt";
      $("ws-indicator").className = "badge warn";
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "status" && msg.status) renderStatus(msg.status);
        if (msg.type === "setup_progress" && msg.setup) renderSetupProgress(msg.setup);
        if (msg.type === "confirmation_requested" || msg.type === "confirmation_cleared" || msg.type === "job_finished") {
          refreshStatus();
        }
      } catch (_) {}
    };
  }

  async function refreshStatus() {
    const s = await api("/api/status");
    renderStatus(s);
  }

  function renderSetupProgress(job) {
    const bar = $("setup-progress-bar");
    const txt = $("setup-progress-text");
    bar.style.width = `${job.percent || 0}%`;
    if (job.status === "running") {
      txt.textContent = `Läuft (${job.stage || ""}): ${job.artifact || ""} ${job.percent || 0}%`;
    } else if (job.status === "completed") {
      const reused = (job.reused_existing || []).length;
      txt.textContent = `Einrichtung abgeschlossen${reused ? ` (${reused} vorhandene Dateien geprüft übernommen)` : ""}.`;
      loadSetup();
      refreshStatus();
    } else if (job.status === "failed") {
      txt.textContent = `Fehler: ${job.error || "Einrichtung fehlgeschlagen"}`;
    } else {
      txt.textContent = "Bereit.";
    }
  }

  async function loadSetup() {
    const [setup, mics, settings] = await Promise.all([
      api("/api/setup/status"),
      api("/api/setup/microphones"),
      api("/api/settings"),
    ]);
    const cfg = settings.config;
    state.config = cfg;
    $("setup-profile").value = cfg.profile || "default";
    $("setup-model-dir").value = cfg.paths.model_dir || "";
    $("setup-profile-dir").value = cfg.paths.profile_dir || "";
    $("setup-ptt-key").value = cfg.trigger.key;
    $("setup-ptt-mode").value = cfg.trigger.mode;
    $("setup-wake-enabled").checked = Boolean(cfg.wake.enabled);

    const micSel = $("setup-mic-select");
    micSel.textContent = "";
    const stdOpt = document.createElement("option");
    stdOpt.value = "standard";
    stdOpt.textContent = "standard (Windows-Standardgerät)";
    micSel.appendChild(stdOpt);
    (mics.devices || []).forEach((d) => {
      const opt = document.createElement("option");
      opt.value = String(d.id);
      opt.textContent = `${d.name} (${d.hostapi})${d.default ? " [Standard]" : ""}`;
      if (cfg.trigger.device === d.name && (!cfg.trigger.device_hostapi || cfg.trigger.device_hostapi === d.hostapi)) {
        opt.selected = true;
      }
      micSel.appendChild(opt);
    });

    const hw = setup.installation.hardware;
    $("setup-hardware-summary").textContent =
      `Empfehlung: ${hw.recommended_acceleration} (${hw.recommended_quantization}) · RAM frei: ${hw.ram_available_mib} / ${hw.ram_total_mib} MiB`;
    $("setup-acc").value = cfg.runtime.acceleration;
    $("setup-quant").value = cfg.runtime.quantization;
    const devSel = $("setup-device");
    devSel.textContent = "";
    const autoDev = document.createElement("option");
    autoDev.value = "";
    autoDev.textContent = "Automatisch wählen";
    devSel.appendChild(autoDev);
    (hw.available_devices || []).forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.id;
      opt.textContent = `${d.id}: ${d.name} (${d.free_mib} MiB frei)`;
      if (cfg.runtime.device === d.id) opt.selected = true;
      devSel.appendChild(opt);
    });

    const tbody = $("setup-artifacts-table").querySelector("tbody");
    tbody.textContent = "";
    (setup.installation.artifacts || []).forEach((art) => {
      const tr = document.createElement("tr");
      const tdRole = document.createElement("td");
      tdRole.textContent = `${art.role} (${art.name})`;
      const tdStat = document.createElement("td");
      tdStat.textContent = art.verified ? "Geprüft vorhanden" : art.partial_bytes > 0 ? "Teildownload" : "Fehlt noch";
      const tdSize = document.createElement("td");
      tdSize.textContent = `${(art.expected_size / (1024 * 1024)).toFixed(1)} MiB (${art.percent}%)`;
      tr.append(tdRole, tdStat, tdSize);
      tbody.appendChild(tr);
    });

    const plist = $("setup-permissions-list");
    plist.textContent = "";
    (setup.permissions || []).forEach((chk) => {
      const li = document.createElement("li");
      const strong = document.createElement("strong");
      strong.textContent = `[${chk.status.toUpperCase()}] ${chk.title}: `;
      const span = document.createElement("span");
      span.textContent = chk.detail;
      li.append(strong, span);
      if (chk.remediation) {
        const p = document.createElement("div");
        p.className = "muted";
        p.textContent = `Lösung: ${chk.remediation}`;
        li.appendChild(p);
      }
      plist.appendChild(li);
    });

    renderSetupProgress(setup.job || { status: "idle" });
  }

  function getNested(obj, dotted) {
    return dotted.split(".").reduce((acc, k) => (acc ? acc[k] : undefined), obj);
  }

  function setNested(obj, dotted, val) {
    const keys = dotted.split(".");
    let cur = obj;
    for (let i = 0; i < keys.length - 1; i++) {
      cur[keys[i]] = cur[keys[i]] || {};
      cur = cur[keys[i]];
    }
    cur[keys[keys.length - 1]] = val;
  }

  async function loadSettings() {
    const data = await api("/api/settings");
    state.config = data.config;
    const form = $("settings-form");
    form.querySelectorAll("[name]").forEach((el) => {
      const v = getNested(data.config, el.name);
      if (el.type === "checkbox") {
        el.checked = Boolean(v);
      } else if (Array.isArray(v)) {
        el.value = v.join(", ");
      } else {
        el.value = v === null || v === undefined ? "" : String(v);
      }
    });
  }

  async function loadHistoryAndSnapshots() {
    const hist = await api("/api/history?limit=50");
    const tbody = $("history-table").querySelector("tbody");
    tbody.textContent = "";
    (hist.entries || []).forEach((entry) => {
      const tr = document.createElement("tr");
      const tdCmd = document.createElement("td");
      tdCmd.textContent = entry.command_preview || entry.job_id.slice(0, 8);
      const tdState = document.createElement("td");
      tdState.textContent = entry.state;
      const tdMsg = document.createElement("td");
      tdMsg.textContent = entry.message;
      const tdTime = document.createElement("td");
      tdTime.textContent = `${entry.elapsed_seconds}s`;
      tr.append(tdCmd, tdState, tdMsg, tdTime);
      tbody.appendChild(tr);
    });

    const listEl = $("snapshots-list");
    listEl.textContent = "";
    try {
      const snaps = await api("/api/snapshots");
      $("snapshot-gate-note").textContent = `${(snaps.snapshots || []).length} gespeicherte Debug-Snapshots.`;
      (snaps.snapshots || []).forEach((snap) => {
        const card = document.createElement("div");
        card.className = "snapshot-card";
        const meta = document.createElement("div");
        meta.textContent = `Ziel: ${snap.target_label || "–"} · Aktion: ${snap.action_type || "–"} · Punkt: ${snap.target_point ? snap.target_point.join(", ") : "–"} · Markierungen: ${(snap.marks || []).length}`;
        const img = document.createElement("img");
        img.src = `/api/snapshots/${encodeURIComponent(snap.id)}/image`;
        img.alt = "Debug-Snapshot";
        card.append(meta, img);
        listEl.appendChild(card);
      });
    } catch (err) {
      $("snapshot-gate-note").textContent = err.message;
    }
  }

  async function loadProfilesAndPrivacy() {
    const [profData, settingsData, statusData] = await Promise.all([
      api("/api/profiles"),
      api("/api/settings"),
      api("/api/status"),
    ]);
    const tbody = $("profiles-table").querySelector("tbody");
    tbody.textContent = "";
    (profData.profiles || []).forEach((p) => {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td");
      tdName.textContent = p.name;
      const tdStatus = document.createElement("td");
      tdStatus.textContent = p.active ? "Aktiv" : p.exists_on_disk ? "Gespeichert" : "Standard";
      const tdAct = document.createElement("td");
      tdAct.className = "row";
      if (!p.active) {
        const actBtn = document.createElement("button");
        actBtn.className = "btn small";
        actBtn.textContent = "Aktivieren";
        actBtn.addEventListener("click", async () => {
          try {
            const res = await api(`/api/profiles/${encodeURIComponent(p.name)}/activate`, { method: "POST" });
            showToast(res.warnings.length ? `Aktiviert mit Hinweis: ${res.warnings.join(" ")}` : `Profil ${p.name} aktiviert.`);
            loadProfilesAndPrivacy();
            refreshStatus();
          } catch (e) { showToast(e.message, "error"); }
        });
        tdAct.appendChild(actBtn);
      }
      if (p.name !== "default" && !p.active && p.exists_on_disk) {
        const delBtn = document.createElement("button");
        delBtn.className = "btn small danger";
        delBtn.textContent = "Löschen";
        delBtn.addEventListener("click", async () => {
          try {
            await api(`/api/profiles/${encodeURIComponent(p.name)}`, { method: "DELETE" });
            showToast(`Profil ${p.name} gelöscht.`);
            loadProfilesAndPrivacy();
          } catch (e) { showToast(e.message, "error"); }
        });
        tdAct.appendChild(delBtn);
      }
      tr.append(tdName, tdStatus, tdAct);
      tbody.appendChild(tr);
    });

    const priv = settingsData.config.privacy;
    $("priv-history").checked = priv.persistent_history;
    $("priv-hist-hours").value = priv.history_retention_hours;
    $("priv-hist-entries").value = priv.history_max_entries;
    $("priv-hist-mb").value = priv.history_max_mb;
    $("priv-snapshots").checked = priv.debug_snapshots;
    $("priv-snap-hours").value = priv.debug_retention_hours;
    $("priv-snap-count").value = priv.debug_max_snapshots;
    $("priv-snap-mb").value = priv.debug_max_mb;

    const st = statusData.storage || {};
    $("storage-usage-box").textContent =
      `Verlauf: ${st.history_entries || 0} dauerhaft (${st.history_bytes || 0} B) · Snapshots: ${st.snapshot_count || 0} (${st.snapshot_bytes || 0} B)`;
  }

  async function initAuthenticated() {
    $("login-view").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    await refreshStatus();
    connectWebSocket();
    const initialHash = location.hash.replace(/^#/, "");
    if (["overview", "setup", "settings", "history", "profiles"].includes(initialHash)) {
      setView(initialHash);
    } else if (state.status && !state.status.setup_completed) {
      setView("setup");
    }
  }

  async function bootstrap() {
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => setView(btn.dataset.view));
    });

    $("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("login-error").classList.add("hidden");
      try {
        const res = await api("/api/auth/session", {
          method: "POST",
          json: { credential: $("credential-input").value },
        });
        state.csrfToken = res.csrf_token;
        $("credential-input").value = "";
        await initAuthenticated();
      } catch (err) {
        $("login-error").textContent = err.message;
        $("login-error").classList.remove("hidden");
      }
    });

    $("logout-btn").addEventListener("click", async () => {
      await api("/api/auth/logout", { method: "POST" });
      state.csrfToken = null;
      if (state.ws) state.ws.close();
      $("app-shell").classList.add("hidden");
      $("login-view").classList.remove("hidden");
    });

    async function toggleVoice(active) {
      try {
        renderStatus(await api("/api/control/voice", { method: "POST", json: { active } }));
        showToast(active ? "Spracheingabe und PTT aktiviert." : "Spracheingabe gestoppt.");
      } catch (e) { showToast(e.message, "error"); }
    }
    $("voice-toggle-btn").addEventListener("click", () => {
      toggleVoice(!(state.status && state.status.voice_active));
    });
    $("banner-voice-start-btn").addEventListener("click", () => toggleVoice(true));

    $("pause-btn").addEventListener("click", async () => {
      const next = !(state.status && state.status.paused);
      renderStatus(await api("/api/control/pause", { method: "POST", json: { paused: next } }));
    });
    $("practice-toggle-btn").addEventListener("click", async () => {
      const next = !(state.status && state.status.practice_mode);
      await api("/api/settings", { method: "PUT", json: { execution: { practice_mode: next } } });
      await refreshStatus();
    });
    $("cancel-btn").addEventListener("click", async () => {
      await api("/api/control/cancel", { method: "POST" });
      showToast("Abbruch angefordert.");
    });
    $("confirm-approve-btn").addEventListener("click", async () => {
      const token = $("confirmation-banner").dataset.token;
      await api("/api/control/confirm", { method: "POST", json: { token } });
    });
    $("confirm-cancel-btn").addEventListener("click", async () => {
      await api("/api/control/cancel", { method: "POST" });
    });
    $("server-start-btn").addEventListener("click", async () => {
      try {
        renderStatus(await api("/api/server/start", { method: "POST" }));
        showToast("Modellserver bereit.");
      } catch (e) { showToast(e.message, "error"); }
    });
    $("server-stop-btn").addEventListener("click", async () => {
      try {
        const res = await api("/api/server/stop", { method: "POST" });
        renderStatus(res.status);
        showToast(res.stopped ? "Modellserver beendet." : "Kein eigener Server aktiv.");
      } catch (e) { showToast(e.message, "error"); }
    });

    async function runProbe(inputEl, outputEl) {
      outputEl.classList.remove("hidden");
      outputEl.textContent = "Wird ausgeführt…";
      try {
        const res = await api("/api/control/command", { method: "POST", json: { text: inputEl.value } });
        outputEl.textContent = JSON.stringify(res, null, 2);
        refreshStatus();
      } catch (e) {
        outputEl.textContent = `Fehler: ${e.message}`;
      }
    }
    $("probe-form").addEventListener("submit", (e) => {
      e.preventDefault();
      runProbe($("probe-input"), $("probe-output"));
    });
    $("setup-probe-btn").addEventListener("click", () => {
      runProbe($("setup-probe-text"), $("setup-probe-output"));
    });

    $("setup-save-paths-btn").addEventListener("click", async () => {
      try {
        await api("/api/settings", {
          method: "PUT",
          json: {
            paths: {
              model_dir: $("setup-model-dir").value.trim() || null,
              profile_dir: $("setup-profile-dir").value.trim() || null,
            },
          },
        });
        showToast("Speicherorte gespeichert.");
        loadSetup();
      } catch (e) { showToast(e.message, "error"); }
    });
    $("setup-mic-refresh-btn").addEventListener("click", loadSetup);
    $("setup-mic-save-btn").addEventListener("click", async () => {
      try {
        await api("/api/setup/microphone", {
          method: "POST",
          json: { selection: $("setup-mic-select").value },
        });
        await api("/api/settings", {
          method: "PUT",
          json: {
            trigger: { key: $("setup-ptt-key").value.trim(), mode: $("setup-ptt-mode").value },
            wake: { enabled: $("setup-wake-enabled").checked },
          },
        });
        showToast("Mikrofon und Trigger gespeichert.");
        loadSetup();
      } catch (e) { showToast(e.message, "error"); }
    });
    $("setup-mic-test-btn").addEventListener("click", async () => {
      $("mic-test-result").textContent = "Messe Mikrofonpegel…";
      try {
        const res = await api("/api/setup/mic-test", { method: "POST" });
        $("mic-meter-bar").style.width = `${res.peak_percent}%`;
        $("mic-test-result").textContent = `${res.device}: RMS ${res.rms_percent}%, Spitze ${res.peak_percent}%${res.signal_detected ? " (Signal erkannt)" : " (sehr leise/stumm)"}`;
      } catch (e) { $("mic-test-result").textContent = `Fehler: ${e.message}`; }
    });
    $("setup-save-hw-btn").addEventListener("click", async () => {
      try {
        await api("/api/settings", {
          method: "PUT",
          json: {
            runtime: {
              acceleration: $("setup-acc").value,
              device: $("setup-device").value || null,
              quantization: $("setup-quant").value,
            },
          },
        });
        showToast("Hardwareauswahl gespeichert.");
        loadSetup();
      } catch (e) { showToast(e.message, "error"); }
    });
    $("setup-install-btn").addEventListener("click", async () => {
      try {
        renderSetupProgress(await api("/api/setup/install", { method: "POST" }));
      } catch (e) { showToast(e.message, "error"); }
    });
    $("setup-recheck-btn").addEventListener("click", loadSetup);
    $("setup-complete-btn").addEventListener("click", async () => {
      await api("/api/setup/complete", { method: "POST" });
      showToast("Einrichtung als abgeschlossen markiert.");
      refreshStatus();
    });

    $("settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const patch = {};
      e.target.querySelectorAll("[name]").forEach((el) => {
        let val;
        if (el.type === "checkbox") {
          val = el.checked;
        } else if (el.type === "number") {
          val = el.value === "" ? null : Number(el.value);
        } else if (el.name === "vision.excluded_apps" || el.name === "vision.excluded_titles") {
          val = el.value.split(",").map((s) => s.trim()).filter(Boolean);
        } else {
          val = el.value.trim() === "" ? null : el.value.trim();
        }
        setNested(patch, el.name, val);
      });
      try {
        const res = await api("/api/settings", { method: "PUT", json: patch });
        const note = $("settings-restart-note");
        if (res.restart_required && res.restart_required.length) {
          note.textContent = `Neustart nötig für: ${res.restart_required.join(", ")}.`;
          note.classList.remove("hidden");
        } else {
          note.classList.add("hidden");
        }
        showToast("Einstellungen gespeichert.");
        refreshStatus();
      } catch (err) { showToast(err.message, "error"); }
    });

    $("clear-history-btn").addEventListener("click", async () => {
      await api("/api/history", { method: "DELETE" });
      showToast("Verlauf gelöscht.");
      loadHistoryAndSnapshots();
    });
    $("clear-snapshots-btn").addEventListener("click", async () => {
      await api("/api/snapshots", { method: "DELETE" });
      showToast("Snapshots gelöscht.");
      loadHistoryAndSnapshots();
    });

    $("create-profile-btn").addEventListener("click", async () => {
      try {
        await api("/api/profiles", { method: "POST", json: { name: $("new-profile-name").value } });
        $("new-profile-name").value = "";
        showToast("Geräteprofil gespeichert.");
        loadProfilesAndPrivacy();
      } catch (e) { showToast(e.message, "error"); }
    });
    $("export-profile-btn").addEventListener("click", async () => {
      const name = (state.status && state.status.profile) || "default";
      const data = await api(`/api/profiles/${encodeURIComponent(name)}/export`);
      $("import-raw-text").value = JSON.stringify(data, null, 2);
      showToast("Profil exportiert (ohne Schlüssel/Stimmprofil).");
    });
    $("import-preview-btn").addEventListener("click", async () => {
      try {
        const res = await api("/api/profiles/import/preview", {
          method: "POST",
          json: {
            raw: $("import-raw-text").value,
            name: $("import-name-input").value.trim() || null,
          },
        });
        $("import-preview-output").textContent = JSON.stringify(res, null, 2);
        $("import-preview-output").classList.remove("hidden");
      } catch (e) { showToast(e.message, "error"); }
    });
    $("import-commit-btn").addEventListener("click", async () => {
      try {
        const res = await api("/api/profiles/import", {
          method: "POST",
          json: {
            raw: $("import-raw-text").value,
            name: $("import-name-input").value.trim() || null,
            activate: true,
          },
        });
        $("import-preview-output").textContent = JSON.stringify(res, null, 2);
        $("import-preview-output").classList.remove("hidden");
        showToast(`Profil ${res.profile_name} importiert und aktiviert.`);
        loadProfilesAndPrivacy();
        refreshStatus();
      } catch (e) { showToast(e.message, "error"); }
    });

    $("privacy-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings", {
          method: "PUT",
          json: {
            privacy: {
              persistent_history: $("priv-history").checked,
              history_retention_hours: Number($("priv-hist-hours").value),
              history_max_entries: Number($("priv-hist-entries").value),
              history_max_mb: Number($("priv-hist-mb").value),
              debug_snapshots: $("priv-snapshots").checked,
              debug_retention_hours: Number($("priv-snap-hours").value),
              debug_max_snapshots: Number($("priv-snap-count").value),
              debug_max_mb: Number($("priv-snap-mb").value),
            },
          },
        });
        showToast("Datenschutzregeln gespeichert.");
        loadProfilesAndPrivacy();
      } catch (err) { showToast(err.message, "error"); }
    });

    const auth = await api("/api/auth/check");
    if (auth.authenticated) {
      state.csrfToken = auth.csrf_token;
      await initAuthenticated();
    } else {
      $("login-view").classList.remove("hidden");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    bootstrap().catch((err) => showToast(err.message, "error"));
  });
})();
