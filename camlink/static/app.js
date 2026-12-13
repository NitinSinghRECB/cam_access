(() => {
  const authOverlay = document.getElementById("authOverlay");
  const authForm = document.getElementById("authForm");
  const pinInput = document.getElementById("pinInput");
  const authError = document.getElementById("authError");
  const appShell = document.getElementById("appShell");

  const statusDot = document.getElementById("statusDot");
  const cameraSelect = document.getElementById("cameraSelect");
  const rescanBtn = document.getElementById("rescanBtn");
  const snapshotPngBtn = document.getElementById("snapshotPngBtn");
  const snapshotJpgBtn = document.getElementById("snapshotJpgBtn");
  const recordBtn = document.getElementById("recordBtn");
  const networkBtn = document.getElementById("networkBtn");
  const drawerToggleBtn = document.getElementById("drawerToggleBtn");
  const fullscreenBtn = document.getElementById("fullscreenBtn");
  const controlsDrawer = document.getElementById("controlsDrawer");

  const stage = document.getElementById("stage");
  const canvas = document.getElementById("videoCanvas");
  const ctx = canvas.getContext("2d", { alpha: false });
  const mjpegImg = document.getElementById("mjpegImg");
  const stagePlaceholder = document.getElementById("stagePlaceholder");

  const hudState = document.getElementById("hudState");
  const hudRes = document.getElementById("hudRes");
  const hudFps = document.getElementById("hudFps");
  const hudCodec = document.getElementById("hudCodec");
  const hudBitrate = document.getElementById("hudBitrate");
  const zoomToggleBtn = document.getElementById("zoomToggleBtn");

  const profileSelect = document.getElementById("profileSelect");
  const jpegQualityRange = document.getElementById("jpegQualityRange");
  const jpegQualityVal = document.getElementById("jpegQualityVal");
  const chroma444Check = document.getElementById("chroma444Check");
  const transportSelect = document.getElementById("transportSelect");
  const mirrorBtn = document.getElementById("mirrorBtn");
  const flipBtn = document.getElementById("flipBtn");
  const rotateBtn = document.getElementById("rotateBtn");
  const webcamEnableCheck = document.getElementById("webcamEnableCheck");
  const webcamSourceSelect = document.getElementById("webcamSourceSelect");
  const webcamStatusText = document.getElementById("webcamStatusText");

  const networkModal = document.getElementById("networkModal");
  const closeNetworkModalBtn = document.getElementById("closeNetworkModalBtn");
  const networkDiagBox = document.getElementById("networkDiagBox");
  const linksGrid = document.getElementById("linksGrid");
  const toggleTunnelBtn = document.getElementById("toggleTunnelBtn");
  const refreshNetworkBtn = document.getElementById("refreshNetworkBtn");

  let ws = null;
  let transportMode = "ws";
  let currentStatus = null;
  let currentCameras = [];
  let decodingFrame = false;
  let pendingFrameBlob = null;
  let mediaRecorder = null;
  let recordedChunks = [];
  let tunnelEnabledState = false;
  let nativeZoom = false;

  function escapeHtml(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  async function copyWithFeedback(btn, text) {
    try {
      await navigator.clipboard.writeText(text);
      const orig = btn.textContent;
      btn.textContent = "Copied!";
      setTimeout(() => { btn.textContent = orig; }, 1500);
    } catch (_) {}
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    if (resp.status === 401) {
      showAuthGate();
      throw new Error("Unauthorized");
    }
    if (!resp.ok) {
      let msg = `Request failed (${resp.status})`;
      try {
        const body = await resp.json();
        if (body.detail) msg = body.detail;
      } catch (_) {}
      throw new Error(msg);
    }
    return resp.json();
  }

  function showAuthGate() {
    closeStream();
    appShell.classList.add("hidden");
    authOverlay.classList.remove("hidden");
    pinInput.focus();
  }

  function showApp() {
    authOverlay.classList.add("hidden");
    appShell.classList.remove("hidden");
  }

  async function init() {
    try {
      const auth = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json());
      if (!auth.authorized) {
        showAuthGate();
        return;
      }
      showApp();
      await loadCamerasAndStatus();
      connectStream();
    } catch (err) {
      showAuthGate();
    }
  }

  authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    authError.classList.add("hidden");
    try {
      const resp = await fetch("/api/auth/login", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin: pinInput.value.trim() }),
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body.detail || "Invalid PIN or access key");
      }
      pinInput.value = "";
      showApp();
      await loadCamerasAndStatus();
      connectStream();
    } catch (err) {
      authError.textContent = err.message;
      authError.classList.remove("hidden");
    }
  });

  async function loadCamerasAndStatus(rescan = false) {
    const [camResp, statusResp] = await Promise.all([
      apiJson(`/api/cameras${rescan ? "?rescan=true" : ""}`),
      apiJson("/api/status"),
    ]);
    currentCameras = camResp.cameras || [];
    currentStatus = statusResp;
    renderCameraSelector(camResp.active_camera_id, currentCameras);
    renderProfileSelector(camResp.active_camera_id, currentCameras, statusResp.requested_profile);
    syncSettingsUI(statusResp);
  }

  function renderCameraSelector(activeId, cameras) {
    cameraSelect.innerHTML = "";
    if (!cameras.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No cameras found (use Share Device Cam)";
      cameraSelect.appendChild(opt);
      return;
    }
    for (const cam of cameras) {
      const opt = document.createElement("option");
      opt.value = cam.id;
      const resLabel = cam.max_width && cam.max_height ? `${cam.max_width}x${cam.max_height}@${cam.max_fps}` : "Auto";
      const tag = cam.source_type === "remote" ? "[Remote] " : "";
      opt.textContent = `${tag}${cam.name} — Max ${resLabel}`;
      if (cam.id === activeId) opt.selected = true;
      cameraSelect.appendChild(opt);
    }
  }

  function renderProfileSelector(activeId, cameras, requestedProfile) {
    profileSelect.innerHTML = "";
    const autoOpt = document.createElement("option");
    autoOpt.value = "auto_max";
    autoOpt.textContent = "★ Maximum Hardware Quality (Auto)";
    profileSelect.appendChild(autoOpt);

    const activeCam = cameras.find((c) => c.id === activeId);
    if (activeCam && Array.isArray(activeCam.profiles)) {
      for (const p of activeCam.profiles) {
        const opt = document.createElement("option");
        const key = `${p.width}x${p.height}@${p.fps}`;
        opt.value = key;
        opt.textContent = `${p.width} × ${p.height} @ ${p.fps} fps (${p.fourcc})`;
        profileSelect.appendChild(opt);
      }
    }
    profileSelect.value = requestedProfile || "auto_max";

    // Populate virtual webcam manual options
    const prevSource = webcamSourceSelect.value || "auto_phone";
    webcamSourceSelect.innerHTML = `
      <option value="auto_phone">Auto (Any Connected Phone)</option>
      <option value="follow_active">Follow Active Viewer Camera</option>
    `;
    for (const cam of cameras) {
      const opt = document.createElement("option");
      opt.value = `manual:${cam.id}`;
      opt.textContent = `Always: ${cam.name}`;
      webcamSourceSelect.appendChild(opt);
    }
    if (Array.from(webcamSourceSelect.options).some((o) => o.value === prevSource)) {
      webcamSourceSelect.value = prevSource;
    }
  }

  function syncSettingsUI(status) {
    jpegQualityRange.value = status.jpeg_quality ?? 96;
    jpegQualityVal.textContent = `${jpegQualityRange.value}%`;
    chroma444Check.checked = Boolean(status.chroma_444);
    rotateBtn.textContent = `Rotate ${status.rotate || 0}°`;
    mirrorBtn.classList.toggle("btn-primary", Boolean(status.mirror));
    flipBtn.classList.toggle("btn-primary", Boolean(status.flip));
    if (status.telemetry) updateTelemetryHUD(status.telemetry);
    if (status.virtual_webcam) updateWebcamUI(status.virtual_webcam);

    const hw = status.hardware_controls || {};
    const bindVal = (id, key) => {
      const el = document.getElementById(id);
      if (el && hw[key] !== undefined && hw[key] !== null) {
        el.textContent = hw[key];
      }
    };
    bindVal("focusVal", "focus");
    bindVal("brightnessVal", "brightness");
    bindVal("contrastVal", "contrast");
    bindVal("saturationVal", "saturation");
    bindVal("sharpnessVal", "sharpness");
    bindVal("exposureVal", "exposure");
    bindVal("zoomVal", "zoom");
  }

  function updateTelemetryHUD(t) {
    if (!t) return;
    const state = (t.state || "idle").toUpperCase();
    hudState.textContent = state;
    statusDot.className = "status-dot";
    if (t.state === "streaming") {
      statusDot.classList.add("live");
      stagePlaceholder.classList.add("hidden");
    } else if (t.state === "opening") {
      statusDot.classList.add("opening");
    } else if (t.state === "error") {
      statusDot.classList.add("error");
      stagePlaceholder.classList.remove("hidden");
      stagePlaceholder.querySelector("h2").textContent = "Camera Error";
      stagePlaceholder.querySelector("p").textContent = t.error || "Unable to read from camera.";
    }

    hudRes.textContent = t.width && t.height ? `${t.width}×${t.height}` : "—";
    hudFps.textContent = t.measured_fps ? `${t.measured_fps} FPS` : "—";
    hudCodec.textContent = `${t.fourcc || "MJPG"} • Q${t.jpeg_quality || 96}${t.chroma_444 ? " 4:4:4" : ""}`;
    hudBitrate.textContent = t.bitrate_mbps ? `${t.bitrate_mbps} Mbps` : "—";
  }

  function closeStream() {
    if (ws) {
      try {
        ws.close();
      } catch (_) {}
      ws = null;
    }
    mjpegImg.src = "";
    mjpegImg.classList.add("hidden");
  }

  function connectStream() {
    closeStream();
    if (transportMode === "mjpeg") {
      canvas.classList.add("hidden");
      mjpegImg.classList.remove("hidden");
      mjpegImg.src = `/api/stream/mjpeg?t=${Date.now()}`;
      stagePlaceholder.classList.add("hidden");
      return;
    }

    mjpegImg.classList.add("hidden");
    canvas.classList.remove("hidden");
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${location.host}/ws/stream`;
    ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";

    ws.onmessage = async (event) => {
      if (typeof event.data === "string") {
        try {
          const msg = JSON.parse(event.data);
          if (msg.type === "telemetry" && msg.telemetry) {
            updateTelemetryHUD(msg.telemetry);
          }
        } catch (_) {}
        return;
      }

      const buf = event.data;
      if (!(buf instanceof ArrayBuffer) || buf.byteLength < 8) return;
      const view = new DataView(buf);
      const headerLen = view.getUint32(0, false);
      if (headerLen <= 0 || 4 + headerLen >= buf.byteLength) return;

      const metaStr = new TextDecoder().decode(new Uint8Array(buf, 4, headerLen));
      try {
        const meta = JSON.parse(metaStr);
        updateTelemetryHUD(meta);
      } catch (_) {}

      const jpegBlob = new Blob([new Uint8Array(buf, 4 + headerLen)], { type: "image/jpeg" });
      pendingFrameBlob = jpegBlob;

      if (!decodingFrame) {
        drainRender();
      }
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send("ack");
      }
    };

    ws.onclose = (ev) => {
      if (ev.code === 4401) {
        showAuthGate();
        return;
      }
      if (transportMode === "ws") {
        statusDot.className = "status-dot opening";
        hudState.textContent = "RECONNECTING";
        setTimeout(() => {
          if (transportMode === "ws" && authOverlay.classList.contains("hidden")) {
            connectStream();
          }
        }, 1200);
      }
    };
  }

  async function drainRender() {
    decodingFrame = true;
    try {
      while (pendingFrameBlob) {
        const blob = pendingFrameBlob;
        pendingFrameBlob = null;
        const bitmap = await createImageBitmap(blob);
        if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
        }
        ctx.drawImage(bitmap, 0, 0);
        bitmap.close();
      }
    } catch (_) {
    } finally {
      decodingFrame = false;
    }
  }

  cameraSelect.addEventListener("change", async () => {
    const camId = cameraSelect.value;
    if (!camId) return;
    stagePlaceholder.classList.remove("hidden");
    stagePlaceholder.querySelector("h2").textContent = "Switching camera...";
    stagePlaceholder.querySelector("p").textContent = "Releasing previous camera and locking maximum quality.";
    const res = await apiJson("/api/cameras/select", {
      method: "POST",
      body: JSON.stringify({ camera_id: camId, profile: "auto_max" }),
    });
    currentStatus = res.status;
    renderProfileSelector(camId, currentCameras, "auto_max");
    if (transportMode === "mjpeg") {
      mjpegImg.src = `/api/stream/mjpeg?t=${Date.now()}`;
    }
  });

  rescanBtn.addEventListener("click", () => loadCamerasAndStatus(true));

  profileSelect.addEventListener("change", async () => {
    const status = await apiJson("/api/settings", {
      method: "POST",
      body: JSON.stringify({ profile: profileSelect.value }),
    });
    syncSettingsUI(status);
  });

  let settingsDebounce = null;
  function sendSettingsDebounced(payload) {
    clearTimeout(settingsDebounce);
    settingsDebounce = setTimeout(async () => {
      const status = await apiJson("/api/settings", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      syncSettingsUI(status);
    }, 120);
  }

  jpegQualityRange.addEventListener("input", () => {
    jpegQualityVal.textContent = `${jpegQualityRange.value}%`;
    sendSettingsDebounced({ jpeg_quality: Number(jpegQualityRange.value) });
  });

  chroma444Check.addEventListener("change", () => {
    sendSettingsDebounced({ chroma_444: chroma444Check.checked });
  });

  transportSelect.addEventListener("change", () => {
    transportMode = transportSelect.value;
    connectStream();
  });

  mirrorBtn.addEventListener("click", async () => {
    const next = !(currentStatus && currentStatus.mirror);
    currentStatus = await apiJson("/api/settings", { method: "POST", body: JSON.stringify({ mirror: next }) });
    syncSettingsUI(currentStatus);
  });

  flipBtn.addEventListener("click", async () => {
    const next = !(currentStatus && currentStatus.flip);
    currentStatus = await apiJson("/api/settings", { method: "POST", body: JSON.stringify({ flip: next }) });
    syncSettingsUI(currentStatus);
  });

  rotateBtn.addEventListener("click", async () => {
    const cur = (currentStatus && currentStatus.rotate) || 0;
    const next = (cur + 90) % 360;
    currentStatus = await apiJson("/api/settings", { method: "POST", body: JSON.stringify({ rotate: next }) });
    syncSettingsUI(currentStatus);
  });

  function updateWebcamUI(vw) {
    if (!vw) return;
    webcamEnableCheck.checked = Boolean(vw.enabled);
    if (vw.source_mode && Array.from(webcamSourceSelect.options).some((o) => o.value === vw.source_mode)) {
      webcamSourceSelect.value = vw.source_mode;
    }
    if (!vw.available) {
      webcamStatusText.textContent = vw.error || "Virtual webcam driver not available";
    } else if (!vw.enabled) {
      webcamStatusText.textContent = `${vw.device_name || "Virtual Webcam"} paused`;
    } else if (vw.running) {
      webcamStatusText.textContent = `LIVE on ${vw.device_name}: ${vw.width}×${vw.height} @ ${vw.fps}fps (${vw.frames_sent} frames)`;
    } else {
      webcamStatusText.textContent = `Ready on ${vw.device_name || "OBS Virtual Camera"} — waiting for phone stream`;
    }
  }

  webcamEnableCheck.addEventListener("change", async () => {
    const vw = await apiJson("/api/webcam/configure", {
      method: "POST",
      body: JSON.stringify({ enabled: webcamEnableCheck.checked }),
    });
    updateWebcamUI(vw);
  });

  webcamSourceSelect.addEventListener("change", async () => {
    const vw = await apiJson("/api/webcam/configure", {
      method: "POST",
      body: JSON.stringify({ source_mode: webcamSourceSelect.value }),
    });
    updateWebcamUI(vw);
  });

  // Hardware sliders
  const hwSliders = [
    ["focusRange", "focusVal", "focus"],
    ["brightnessRange", "brightnessVal", "brightness"],
    ["contrastRange", "contrastVal", "contrast"],
    ["saturationRange", "saturationVal", "saturation"],
    ["sharpnessRange", "sharpnessVal", "sharpness"],
    ["exposureRange", "exposureVal", "exposure"],
    ["zoomRange", "zoomVal", "zoom"],
  ];
  for (const [inputId, labelId, key] of hwSliders) {
    const el = document.getElementById(inputId);
    const lbl = document.getElementById(labelId);
    if (!el) continue;
    el.addEventListener("input", () => {
      if (lbl) lbl.textContent = el.value;
      sendSettingsDebounced({ hardware: { [key]: Number(el.value) } });
    });
  }
  document.getElementById("autofocusCheck").addEventListener("change", (e) => {
    sendSettingsDebounced({ hardware: { autofocus: e.target.checked ? 1 : 0 } });
  });

  // Snapshots
  function triggerDownload(url) {
    const a = document.createElement("a");
    a.href = url;
    a.download = "";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }
  snapshotPngBtn.addEventListener("click", () => triggerDownload("/api/snapshot?format=png"));
  snapshotJpgBtn.addEventListener("click", () => triggerDownload("/api/snapshot?format=jpg"));

  // Recording via MediaRecorder on full-res canvas
  recordBtn.addEventListener("click", () => {
    if (mediaRecorder && mediaRecorder.state === "recording") {
      mediaRecorder.stop();
      recordBtn.textContent = "Record";
      recordBtn.classList.remove("btn-danger");
      return;
    }
    if (!canvas.width || !canvas.height) return;
    const stream = canvas.captureStream(30);
    const mime = MediaRecorder.isTypeSupported("video/webm;codecs=vp9")
      ? "video/webm;codecs=vp9"
      : "video/webm";
    recordedChunks = [];
    mediaRecorder = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 12_000_000 });
    mediaRecorder.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) recordedChunks.push(ev.data);
    };
    mediaRecorder.onstop = () => {
      const blob = new Blob(recordedChunks, { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `camlink-recording-${Date.now()}.webm`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    };
    mediaRecorder.start(500);
    recordBtn.textContent = "Stop Rec";
    recordBtn.classList.add("btn-danger");
  });

  drawerToggleBtn.addEventListener("click", () => {
    controlsDrawer.classList.toggle("hidden");
  });

  fullscreenBtn.addEventListener("click", () => {
    if (!document.fullscreenElement) {
      stage.requestFullscreen().catch(() => {});
    } else {
      document.exitFullscreen().catch(() => {});
    }
  });

  zoomToggleBtn.addEventListener("click", () => {
    nativeZoom = !nativeZoom;
    stage.classList.toggle("native-zoom", nativeZoom);
    zoomToggleBtn.textContent = nativeZoom ? "1:1" : "Fit";
  });

  // Network modal
  async function loadNetworkModal() {
    networkModal.classList.remove("hidden");
    networkDiagBox.textContent = "Inspecting network links, UPnP status, and global HTTPS tunnel...";
    const data = await apiJson("/api/network");
    tunnelEnabledState = Boolean(data.tunnel && data.tunnel.state === "running");
    toggleTunnelBtn.textContent = tunnelEnabledState ? "Stop Global Tunnel" : "Enable Global Tunnel";

    const lines = [
      `<strong>NAT Diagnosis (${escapeHtml(data.nat_mode)}):</strong> ${escapeHtml(data.nat_note)}`,
      data.firewall_note ? `<br/><strong>Windows Firewall:</strong> <code>${escapeHtml(data.firewall_note)}</code>` : "",
      data.pin ? `<br/><strong>Access PIN:</strong> <code>${escapeHtml(data.pin)}</code>` : "",
      data.tunnel && data.tunnel.error ? `<br/><strong>Tunnel Note:</strong> ${escapeHtml(data.tunnel.error)}` : "",
    ];
    networkDiagBox.innerHTML = lines.join("");

    linksGrid.innerHTML = "";
    for (const item of data.links || []) {
      const card = document.createElement("div");
      card.className = "link-card";
      card.innerHTML = `
        <div class="link-card-title">${escapeHtml(item.label)}</div>
        <div class="link-card-hint">${escapeHtml(item.reachable_hint)}</div>
        <div class="link-url">${escapeHtml(item.url)}</div>
        <div class="btn-row">
          <button class="btn btn-sm copy-direct">Copy Viewer URL</button>
          <button class="btn btn-sm btn-primary copy-magic">Copy 1-Click Viewer</button>
          <button class="btn btn-sm copy-phone">Copy Phone-as-Webcam</button>
        </div>
        ${item.publish_qr_svg ? `<div class="qr-wrap" title="Scan on phone to use phone as PC webcam">${item.publish_qr_svg}</div>` : (item.qr_svg ? `<div class="qr-wrap">${item.qr_svg}</div>` : "")}
      `;
      const directBtn = card.querySelector(".copy-direct");
      const magicBtn = card.querySelector(".copy-magic");
      const phoneBtn = card.querySelector(".copy-phone");
      directBtn.addEventListener("click", () => copyWithFeedback(directBtn, item.url));
      magicBtn.addEventListener("click", () => copyWithFeedback(magicBtn, item.magic_url));
      phoneBtn.addEventListener("click", () => copyWithFeedback(phoneBtn, item.publish_magic_url || item.publish_url));
      linksGrid.appendChild(card);
    }
  }

  networkBtn.addEventListener("click", loadNetworkModal);
  refreshNetworkBtn.addEventListener("click", loadNetworkModal);
  closeNetworkModalBtn.addEventListener("click", () => networkModal.classList.add("hidden"));

  toggleTunnelBtn.addEventListener("click", async () => {
    toggleTunnelBtn.disabled = true;
    toggleTunnelBtn.textContent = tunnelEnabledState ? "Stopping..." : "Starting Tunnel...";
    try {
      await apiJson("/api/tunnel/toggle", {
        method: "POST",
        body: JSON.stringify({ enabled: !tunnelEnabledState }),
      });
      await loadNetworkModal();
    } finally {
      toggleTunnelBtn.disabled = false;
    }
  });

  init();
})();
