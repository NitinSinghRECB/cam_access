(() => {
  const authOverlay = document.getElementById("authOverlay");
  const authForm = document.getElementById("authForm");
  const pinInput = document.getElementById("pinInput");
  const authError = document.getElementById("authError");
  const publishShell = document.getElementById("publishShell");

  const deviceSelect = document.getElementById("deviceSelect");
  const deviceNameInput = document.getElementById("deviceNameInput");
  const qualitySelect = document.getElementById("qualitySelect");
  const togglePublishBtn = document.getElementById("togglePublishBtn");
  const pubDot = document.getElementById("pubDot");
  const pubStats = document.getElementById("pubStats");
  const localPreview = document.getElementById("localPreview");

  let stream = null;
  let ws = null;
  let running = false;
  let timer = null;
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
    // Request brief permission so device labels become visible
    try {
      const temp = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
      temp.getTracks().forEach((t) => t.stop());
    } catch (_) {}

    const devs = await navigator.mediaDevices.enumerateDevices();
    const cams = devs.filter((d) => d.kind === "videoinput");
    deviceSelect.innerHTML = "";
    cams.forEach((c, i) => {
      const opt = document.createElement("option");
      opt.value = c.deviceId;
      opt.textContent = c.label || `Camera ${i + 1}`;
      deviceSelect.appendChild(opt);
    });
    if (cams.length && !deviceNameInput.value) {
      deviceNameInput.value = cams[0].label || "Remote Browser Camera";
    }
  }

  deviceSelect.addEventListener("change", () => {
    const selected = deviceSelect.options[deviceSelect.selectedIndex];
    if (selected) deviceNameInput.value = selected.textContent;
  });

  async function startStreaming() {
    const devId = deviceSelect.value;
    const videoConstraint = devId
      ? { deviceId: { exact: devId }, width: { ideal: 4096 }, height: { ideal: 2160 }, frameRate: { ideal: 60 } }
      : { width: { ideal: 4096 }, height: { ideal: 2160 }, frameRate: { ideal: 60 } };

    stream = await navigator.mediaDevices.getUserMedia({ video: videoConstraint, audio: false });
    const track = stream.getVideoTracks()[0];
    if (track && typeof track.getCapabilities === "function") {
      const caps = track.getCapabilities();
      const maxW = caps.width && caps.width.max ? caps.width.max : 3840;
      const maxH = caps.height && caps.height.max ? caps.height.max : 2160;
      const maxFps = caps.frameRate && caps.frameRate.max ? Math.min(60, caps.frameRate.max) : 30;
      try {
        await track.applyConstraints({
          width: { ideal: maxW },
          height: { ideal: maxH },
          frameRate: { ideal: maxFps },
        });
      } catch (_) {}
    }

    localPreview.srcObject = stream;
    await localPreview.play();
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

    ws.send(
      JSON.stringify({
        type: "register",
        name: deviceNameInput.value.trim() || "Remote Browser Camera",
        width: w,
        height: h,
        fps,
      })
    );

    running = true;
    pubDot.className = "status-dot live";
    togglePublishBtn.textContent = "Stop Streaming";
    togglePublishBtn.className = "btn btn-danger";
    pubStats.textContent = `Streaming live at ${w}×${h} @ ${fps}fps — open main viewer on any device to watch.`;

    let busy = false;
    const intervalMs = Math.max(16, Math.round(1000 / Math.min(30, fps)));
    timer = setInterval(async () => {
      if (!running || busy || !ws || ws.readyState !== WebSocket.OPEN) return;
      if (ws.bufferedAmount > 2_000_000) return;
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
        }
      } finally {
        busy = false;
      }
    }, intervalMs);
  }

  function stopStreaming() {
    running = false;
    clearInterval(timer);
    timer = null;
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
    togglePublishBtn.textContent = "Start Max-Quality Stream";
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
