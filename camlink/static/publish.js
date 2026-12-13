(() => {
  const authOverlay = document.getElementById("authOverlay");
  const authForm = document.getElementById("authForm");
  const pinInput = document.getElementById("pinInput");
  const authError = document.getElementById("authError");
  const publishShell = document.getElementById("publishShell");

  const tapStartCard = document.getElementById("tapStartCard");
  const tapStartBtn = document.getElementById("tapStartBtn");
  const backCamBtn = document.getElementById("backCamBtn");
  const frontCamBtn = document.getElementById("frontCamBtn");
  const deviceSelect = document.getElementById("deviceSelect");
  const resModeSelect = document.getElementById("resModeSelect");
  const deviceNameInput = document.getElementById("deviceNameInput");
  const qualitySelect = document.getElementById("qualitySelect");
  const torchBtn = document.getElementById("torchBtn");
  const togglePublishBtn = document.getElementById("togglePublishBtn");
  const pubDot = document.getElementById("pubDot");
  const pubStats = document.getElementById("pubStats");
  const localPreview = document.getElementById("localPreview");

  let stream = null;
  let ws = null;
  let running = false;
  let timer = null;
  let wakeLock = null;
  let preferredFacing = "environment";
  let torchSupported = false;
  let torchOn = false;
  let knownLenses = [];
  let activeLensId = "";
  let currentW = 0;
  let currentH = 0;
  let currentFps = 30;
  let webcamLabel = "PC Virtual Webcam";
  const offCanvas = document.createElement("canvas");
  const offCtx = offCanvas.getContext("2d", { alpha: false });

  function inferFacing(label) {
    const low = (label || "").toLowerCase();
    if (low.includes("front") || low.includes("user") || low.includes("selfie") || low.includes("facetime")) {
      return "front";
    }
    if (low.includes("back") || low.includes("rear") || low.includes("environment") || low.includes("wide") || low.includes("tele")) {
      return "back";
    }
    return "other";
  }

  function updateFacingButtons() {
    backCamBtn.classList.toggle("btn-primary", preferredFacing === "environment");
    frontCamBtn.classList.toggle("btn-primary", preferredFacing === "user");
  }

  async function init() {
    try {
      const auth = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json());
      if (!auth.authorized) {
        authOverlay.classList.remove("hidden");
        return;
      }
      publishShell.classList.remove("hidden");
      await tryAutoConnect();
    } catch (_) {
      authOverlay.classList.remove("hidden");
    }
  }

  authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    authError.classList.add("hidden");
    const resp = await fetch("/api/auth/login", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pin: pinInput.value.trim() }),
    });
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      authError.textContent = body.detail || "Invalid PIN";
      authError.classList.remove("hidden");
      return;
    }
    authOverlay.classList.add("hidden");
    publishShell.classList.remove("hidden");
    await tryAutoConnect();
  });

  async function tryAutoConnect() {
    try {
      await startStreaming();
      tapStartCard.classList.add("hidden");
    } catch (err) {
      tapStartCard.classList.remove("hidden");
      pubStats.textContent = `Tap "Enable Camera & Stream" above to start (${err.message}).`;
    }
  }

  tapStartBtn.addEventListener("click", async () => {
    try {
      tapStartCard.classList.add("hidden");
      await startStreaming();
    } catch (err) {
      tapStartCard.classList.remove("hidden");
      pubStats.textContent = `Camera permission error: ${err.message}`;
    }
  });

  async function refreshLenses(selectedDeviceId) {
    const devs = await navigator.mediaDevices.enumerateDevices();
    const cams = devs.filter((d) => d.kind === "videoinput");
    knownLenses = cams.map((c, idx) => ({
      deviceId: c.deviceId,
      label: c.label || `Camera ${idx + 1}`,
      facing: inferFacing(c.label || ""),
    }));

    deviceSelect.innerHTML = "";
    knownLenses.forEach((l) => {
      const opt = document.createElement("option");
      opt.value = l.deviceId;
      opt.textContent = l.label;
      deviceSelect.appendChild(opt);
    });

    if (selectedDeviceId && knownLenses.some((l) => l.deviceId === selectedDeviceId)) {
      deviceSelect.value = selectedDeviceId;
      activeLensId = selectedDeviceId;
    } else if (knownLenses.length) {
      activeLensId = deviceSelect.value;
    }

    if (!deviceNameInput.value) {
      const active = knownLenses.find((l) => l.deviceId === activeLensId);
      deviceNameInput.value = active ? active.label : "Phone Camera";
    }
  }

  function targetDimensions() {
    const mode = resModeSelect.value;
    if (mode === "1080p") return { w: 1920, h: 1080 };
    if (mode === "720p") return { w: 1280, h: 720 };
    return { w: 4096, h: 2160 };
  }

  async function requestWakeLock() {
    try {
      if ("wakeLock" in navigator && !wakeLock) {
        wakeLock = await navigator.wakeLock.request("screen");
      }
    } catch (_) {}
  }

  function releaseWakeLock() {
    if (wakeLock) {
      try { wakeLock.release(); } catch (_) {}
      wakeLock = null;
    }
  }

  async function openCameraStream({ deviceId = null, facing = preferredFacing } = {}) {
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      stream = null;
    }

    const { w: targetW, h: targetH } = targetDimensions();
    let constraint;
    if (deviceId) {
      constraint = { deviceId: { exact: deviceId }, width: { ideal: targetW }, height: { ideal: targetH }, frameRate: { ideal: 60 } };
    } else {
      constraint = { facingMode: { ideal: facing }, width: { ideal: targetW }, height: { ideal: targetH }, frameRate: { ideal: 60 } };
    }

    stream = await navigator.mediaDevices.getUserMedia({ video: constraint, audio: false });
    const track = stream.getVideoTracks()[0];
    torchSupported = false;
    torchOn = false;
    torchBtn.classList.add("hidden");

    if (track && typeof track.getCapabilities === "function") {
      const caps = track.getCapabilities();
      const capW = caps.width && caps.width.max ? caps.width.max : targetW;
      const capH = caps.height && caps.height.max ? caps.height.max : targetH;
      const useW = resModeSelect.value === "max" ? capW : Math.min(targetW, capW);
      const useH = resModeSelect.value === "max" ? capH : Math.min(targetH, capH);
      const maxFps = caps.frameRate && caps.frameRate.max ? Math.min(60, caps.frameRate.max) : 30;
      try {
        await track.applyConstraints({
          width: { ideal: useW },
          height: { ideal: useH },
          frameRate: { ideal: maxFps },
        });
      } catch (_) {}

      if (caps.torch) {
        torchSupported = true;
        torchBtn.classList.remove("hidden");
        torchBtn.textContent = "Flashlight: OFF";
        torchBtn.classList.remove("btn-primary");
      }
    }

    localPreview.srcObject = stream;
    await localPreview.play();
    await requestWakeLock();

    const settings = track ? track.getSettings() : {};
    currentW = settings.width || localPreview.videoWidth || 1280;
    currentH = settings.height || localPreview.videoHeight || 720;
    currentFps = Math.round(settings.frameRate || 30);

    if (settings.facingMode === "user") {
      preferredFacing = "user";
    } else if (settings.facingMode === "environment") {
      preferredFacing = "environment";
    } else if (facing) {
      preferredFacing = facing;
    }
    updateFacingButtons();

    await refreshLenses(settings.deviceId || deviceId || "");
    sendStateMetadata();
  }

  function sendStateMetadata(msgType = "lenses") {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const activeLens = knownLenses.find((l) => l.deviceId === activeLensId);
    const activeFacing = preferredFacing === "user" ? "front" : "back";
    const labelBase = deviceNameInput.value.trim() || (activeLens ? activeLens.label : "Phone Camera");
    ws.send(
      JSON.stringify({
        type: msgType,
        name: labelBase,
        width: currentW,
        height: currentH,
        fps: currentFps,
        lenses: knownLenses,
        active_lens_id: activeLensId,
        active_facing: activeFacing,
        torch_supported: torchSupported,
        torch_on: torchOn,
        res_mode: resModeSelect.value,
      })
    );
  }

  async function handleRemoteCommand(cmd) {
    const action = cmd.action;
    if (action === "switch_lens") {
      if (cmd.device_id && knownLenses.some((l) => l.deviceId === cmd.device_id)) {
        const target = knownLenses.find((l) => l.deviceId === cmd.device_id);
        if (target && target.facing === "front") preferredFacing = "user";
        else if (target && target.facing === "back") preferredFacing = "environment";
        await openCameraStream({ deviceId: cmd.device_id, facing: preferredFacing });
      } else if (cmd.facing === "front" || cmd.facing === "user") {
        preferredFacing = "user";
        const frontMatch = knownLenses.find((l) => l.facing === "front");
        await openCameraStream({
          deviceId: frontMatch ? frontMatch.deviceId : null,
          facing: "user",
        });
      } else if (cmd.facing === "back" || cmd.facing === "environment") {
        preferredFacing = "environment";
        const backMatch = knownLenses.find((l) => l.facing === "back");
        await openCameraStream({
          deviceId: backMatch ? backMatch.deviceId : null,
          facing: "environment",
        });
      }
    } else if (action === "set_resolution" && cmd.mode) {
      resModeSelect.value = cmd.mode;
      await openCameraStream({ deviceId: activeLensId || null, facing: preferredFacing });
    } else if (action === "set_torch" && typeof cmd.torch === "boolean") {
      await setTorch(cmd.torch);
    } else if (action === "set_quality" && cmd.quality) {
      qualitySelect.value = String(cmd.quality);
    }
  }

  async function setTorch(enabled) {
    if (!stream) return;
    const track = stream.getVideoTracks()[0];
    if (!track || !torchSupported) return;
    try {
      await track.applyConstraints({ advanced: [{ torch: enabled }] });
      torchOn = enabled;
      torchBtn.textContent = torchOn ? "Flashlight: ON" : "Flashlight: OFF";
      torchBtn.classList.toggle("btn-primary", torchOn);
      sendStateMetadata("state");
    } catch (_) {}
  }

  async function startStreaming() {
    await openCameraStream({ facing: preferredFacing });

    if (!ws || ws.readyState !== WebSocket.OPEN) {
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${location.host}/ws/publish`);
      ws.binaryType = "arraybuffer";

      await new Promise((resolve, reject) => {
        ws.onopen = resolve;
        ws.onerror = reject;
      });

      ws.onmessage = async (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "registered" && msg.virtual_webcam) {
            const vw = msg.virtual_webcam;
            if (vw.available && vw.enabled) {
              webcamLabel = `PC Webcam (${vw.device_name || "OBS Virtual Camera"})`;
            }
          } else if (msg.type === "command") {
            await handleRemoteCommand(msg);
          }
        } catch (_) {}
      };

      ws.onclose = () => {
        if (running) {
          pubDot.className = "status-dot opening";
          pubStats.textContent = "Connection dropped — tap Start Webcam Stream to reconnect.";
        }
      };
    }

    sendStateMetadata("register");

    running = true;
    pubDot.className = "status-dot live";
    togglePublishBtn.textContent = "Stop Webcam Stream";
    togglePublishBtn.className = "btn btn-danger";
    pubStats.textContent = `LIVE -> ${webcamLabel} at ${currentW}×${currentH} @ ${currentFps}fps.`;

    clearInterval(timer);
    let busy = false;
    let sentFrames = 0;
    let winStart = performance.now();
    const intervalMs = Math.max(16, Math.round(1000 / Math.min(30, currentFps || 30)));

    timer = setInterval(async () => {
      if (!running || busy || !ws || ws.readyState !== WebSocket.OPEN) return;
      if (ws.bufferedAmount > 1_800_000) return;
      const vw = localPreview.videoWidth;
      const vh = localPreview.videoHeight;
      if (!vw || !vh) return;
      busy = true;
      try {
        if (offCanvas.width !== vw || offCanvas.height !== vh) {
          offCanvas.width = vw;
          offCanvas.height = vh;
        }
        offCtx.drawImage(localPreview, 0, 0, vw, vh);
        const q = Number(qualitySelect.value || 0.96);
        const blob = await new Promise((res) => offCanvas.toBlob(res, "image/jpeg", q));
        if (blob && ws && ws.readyState === WebSocket.OPEN) {
          const metaBytes = new TextEncoder().encode(JSON.stringify({ width: vw, height: vh }));
          const jpegBuf = await blob.arrayBuffer();
          const pkt = new Uint8Array(4 + metaBytes.byteLength + jpegBuf.byteLength);
          new DataView(pkt.buffer).setUint32(0, metaBytes.byteLength, false);
          pkt.set(metaBytes, 4);
          pkt.set(new Uint8Array(jpegBuf), 4 + metaBytes.byteLength);
          ws.send(pkt.buffer);

          sentFrames += 1;
          const now = performance.now();
          if (now - winStart >= 1500) {
            const realFps = ((sentFrames * 1000) / (now - winStart)).toFixed(1);
            const kb = Math.round(jpegBuf.byteLength / 1024);
            const side = preferredFacing === "user" ? "Front" : "Back";
            pubStats.textContent = `LIVE [${side}] -> ${webcamLabel} • ${vw}×${vh} • ${realFps} fps • ${kb} KB/frame`;
            sentFrames = 0;
            winStart = now;
          }
        }
      } finally {
        busy = false;
      }
    }, intervalMs);
  }

  backCamBtn.addEventListener("click", async () => {
    preferredFacing = "environment";
    const match = knownLenses.find((l) => l.facing === "back");
    if (running) {
      await openCameraStream({ deviceId: match ? match.deviceId : null, facing: "environment" });
    } else {
      updateFacingButtons();
    }
  });

  frontCamBtn.addEventListener("click", async () => {
    preferredFacing = "user";
    const match = knownLenses.find((l) => l.facing === "front");
    if (running) {
      await openCameraStream({ deviceId: match ? match.deviceId : null, facing: "user" });
    } else {
      updateFacingButtons();
    }
  });

  deviceSelect.addEventListener("change", async () => {
    const devId = deviceSelect.value;
    const lens = knownLenses.find((l) => l.deviceId === devId);
    if (lens && lens.facing === "front") preferredFacing = "user";
    else if (lens && lens.facing === "back") preferredFacing = "environment";
    if (running) {
      await openCameraStream({ deviceId: devId, facing: preferredFacing });
    }
  });

  resModeSelect.addEventListener("change", async () => {
    if (running) {
      await openCameraStream({ deviceId: activeLensId || null, facing: preferredFacing });
    }
  });

  torchBtn.addEventListener("click", () => setTorch(!torchOn));

  function stopStreaming() {
    running = false;
    clearInterval(timer);
    timer = null;
    releaseWakeLock();
    torchBtn.classList.add("hidden");
    if (ws) {
      try { ws.close(); } catch (_) {}
      ws = null;
    }
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      stream = null;
    }
    localPreview.srcObject = null;
    pubDot.className = "status-dot";
    togglePublishBtn.textContent = "Start Webcam Stream";
    togglePublishBtn.className = "btn btn-primary";
    pubStats.textContent = "Stopped.";
  }

  togglePublishBtn.addEventListener("click", async () => {
    if (running) {
      stopStreaming();
    } else {
      try {
        tapStartCard.classList.add("hidden");
        await startStreaming();
      } catch (err) {
        stopStreaming();
        pubStats.textContent = `Error: ${err.message}`;
      }
    }
  });

  init();
})();
