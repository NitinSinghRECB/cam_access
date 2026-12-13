(() => {
  const authOverlay = document.getElementById("authOverlay");
  const authForm = document.getElementById("authForm");
  const pinInput = document.getElementById("pinInput");
  const authError = document.getElementById("authError");
  const publishShell = document.getElementById("publishShell");

  const deviceSelect = document.getElementById("deviceSelect");
  const flipCamBtn = document.getElementById("flipCamBtn");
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
  let torchOn = false;
  const offCanvas = document.createElement("canvas");
  const offCtx = offCanvas.getContext("2d", { alpha: false });

  async function init() {
    const auth = await fetch("/api/auth/status", { credentials: "same-origin" }).then((r) => r.json());
    if (!auth.authorized) {
      authOverlay.classList.remove("hidden");
      return;
    }
    publishShell.classList.remove("hidden");
    await populateCameras();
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
    await populateCameras();
  });

  async function populateCameras() {
    try {
      const temp = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: preferredFacing } },
        audio: false,
      });
      temp.getTracks().forEach((t) => t.stop());
    } catch (_) {}

    const devs = await navigator.mediaDevices.enumerateDevices();
    const cams = devs.filter((d) => d.kind === "videoinput");
    deviceSelect.innerHTML = "";
    let backIndex = -1;
    cams.forEach((c, i) => {
      const opt = document.createElement("option");
      opt.value = c.deviceId;
      opt.textContent = c.label || `Camera ${i + 1}`;
      deviceSelect.appendChild(opt);
      const low = (c.label || "").toLowerCase();
      if (backIndex === -1 && (low.includes("back") || low.includes("rear") || low.includes("environment"))) {
        backIndex = i;
      }
    });
    if (backIndex >= 0) {
      deviceSelect.selectedIndex = backIndex;
    }
    const sel = deviceSelect.options[deviceSelect.selectedIndex];
    if (sel) {
      deviceNameInput.value = sel.textContent;
    }
  }

  deviceSelect.addEventListener("change", async () => {
    const selected = deviceSelect.options[deviceSelect.selectedIndex];
    if (selected) deviceNameInput.value = selected.textContent;
    if (running) {
      stopStreaming();
      await startStreaming();
    }
  });

  flipCamBtn.addEventListener("click", async () => {
    preferredFacing = preferredFacing === "environment" ? "user" : "environment";
    const cams = Array.from(deviceSelect.options);
    const needle = preferredFacing === "environment" ? ["back", "rear", "environment"] : ["front", "user", "selfie"];
    const match = cams.find((o) => needle.some((k) => o.textContent.toLowerCase().includes(k)));
    if (match) {
      deviceSelect.value = match.value;
      deviceNameInput.value = match.textContent;
    }
    if (running) {
      stopStreaming();
      await startStreaming();
    }
  });

  resModeSelect.addEventListener("change", async () => {
    if (running) {
      stopStreaming();
      await startStreaming();
    }
  });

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

  function targetDimensions() {
    const mode = resModeSelect.value;
    if (mode === "1080p") return { w: 1920, h: 1080 };
    if (mode === "720p") return { w: 1280, h: 720 };
    return { w: 4096, h: 2160 };
  }

  async function startStreaming() {
    const devId = deviceSelect.value;
    const { w: targetW, h: targetH } = targetDimensions();
    const videoConstraint = devId
      ? { deviceId: { exact: devId }, width: { ideal: targetW }, height: { ideal: targetH }, frameRate: { ideal: 60 } }
      : { facingMode: { ideal: preferredFacing }, width: { ideal: targetW }, height: { ideal: targetH }, frameRate: { ideal: 60 } };

    stream = await navigator.mediaDevices.getUserMedia({ video: videoConstraint, audio: false });
    const track = stream.getVideoTracks()[0];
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
        torchBtn.classList.remove("hidden");
        torchBtn.textContent = "Flashlight: OFF";
      }
    }

    localPreview.srcObject = stream;
    await localPreview.play();
    await requestWakeLock();

    const settings = track ? track.getSettings() : {};
    const w = settings.width || localPreview.videoWidth || 1280;
    const h = settings.height || localPreview.videoHeight || 720;
    const fps = Math.round(settings.frameRate || 30);

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws/publish`);
    ws.binaryType = "arraybuffer";

    await new Promise((resolve, reject) => {
      ws.onopen = resolve;
      ws.onerror = reject;
    });

    let webcamLabel = "PC Virtual Webcam";
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "registered" && msg.virtual_webcam) {
          const vw = msg.virtual_webcam;
          if (vw.available && vw.enabled) {
            webcamLabel = `PC Webcam (${vw.device_name || "OBS Virtual Camera"})`;
            pubStats.textContent = `LIVE -> ${webcamLabel} at ${w}×${h} @ ${fps}fps.`;
          }
        }
      } catch (_) {}
    };

    ws.send(
      JSON.stringify({
        type: "register",
        name: deviceNameInput.value.trim() || "Phone Camera",
        width: w,
        height: h,
        fps,
      })
    );

    running = true;
    pubDot.className = "status-dot live";
    togglePublishBtn.textContent = "Stop Webcam Stream";
    togglePublishBtn.className = "btn btn-danger";
    pubStats.textContent = `LIVE -> ${webcamLabel} at ${w}×${h} @ ${fps}fps.`;

    let busy = false;
    let sentFrames = 0;
    let winStart = performance.now();
    const intervalMs = Math.max(16, Math.round(1000 / Math.min(30, fps)));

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
            pubStats.textContent = `LIVE -> ${webcamLabel} • ${vw}×${vh} • ${realFps} fps • ${kb} KB/frame`;
            sentFrames = 0;
            winStart = now;
          }
        }
      } finally {
        busy = false;
      }
    }, intervalMs);
  }

  torchBtn.addEventListener("click", async () => {
    if (!stream) return;
    const track = stream.getVideoTracks()[0];
    if (!track) return;
    torchOn = !torchOn;
    try {
      await track.applyConstraints({ advanced: [{ torch: torchOn }] });
      torchBtn.textContent = torchOn ? "Flashlight: ON" : "Flashlight: OFF";
      torchBtn.classList.toggle("btn-primary", torchOn);
    } catch (_) {
      torchOn = !torchOn;
    }
  });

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
        await startStreaming();
      } catch (err) {
        stopStreaming();
        pubStats.textContent = `Error: ${err.message}`;
      }
    }
  });

  init();
})();
