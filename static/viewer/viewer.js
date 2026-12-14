(() => {
  const $ = id => document.getElementById(id);

  function renderLucide(rootEl) {
    if (window.lucide && window.lucide.createIcons) {
      window.lucide.createIcons({ icons: window.lucide.icons, root: rootEl || document });
    }
  }
  function setIconUi(el, iconName, text = "") {
    if (!el) return;
    const textStr = text ? String(text) : "";
    if (
      el.dataset.wtIcon === iconName
      && (el.dataset.wtText || "") === textStr
      && el.querySelector("svg")
    ) {
      return;
    }
    el.dataset.wtIcon = iconName;
    el.dataset.wtText = textStr;
    el.textContent = "";
    const i = document.createElement("i");
    i.setAttribute("data-lucide", iconName);
    el.appendChild(i);
    if (textStr) el.appendChild(document.createTextNode(" " + textStr));
    renderLucide(el);
  }
  renderLucide(document);
  const fmt = s => {
    s = Math.max(0, Math.floor(s || 0));
    const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
    return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0");
  };

  const stage = $("stage"), v = $("v");
  let ws, pc, joined = false, isHost = false, canControl = false, paused = false, duration = 0, gotState = false;
  let currentMode = "lobby", hasVideo = false, hasSubtitles = false, subsEnabled = true, scheduledAt = null;
  let dragging = false, overBar = false, hideT, toastT, flashT, tapT, lastTap = 0, wl = null, ovMode = "join";
  let lastPos = 0, lastPosAt = 0, seekTarget = null, seekTargetAt = 0;

  const qs = new URLSearchParams(location.search);
  const urlPin = qs.get("pin") || "";
  if (urlPin) $("pinInput").value = urlPin;
  const savedNick = localStorage.getItem("wt_nick") || "";
  if (savedNick) $("nickInput").value = savedNick;

  const send = o => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };

  function toast(t) {
    const el = $("toast");
    el.textContent = t;
    el.classList.add("on");
    clearTimeout(toastT);
    toastT = setTimeout(() => el.classList.remove("on"), 2400);
  }

  function flash(txt, side) {
    const f = $("flash");
    f.textContent = txt;
    f.className = side + " on";
    clearTimeout(flashT);
    flashT = setTimeout(() => f.classList.remove("on"), 600);
  }

  function setFill(r) {
    const max = parseFloat(r.max) || 1;
    r.style.setProperty("--p", (parseFloat(r.value) / max * 100) + "%");
  }

  function setOverlay(msg, mode, opts = {}) {
    const ov = $("ov");
    if (!msg) {
      ov.classList.add("off");
      return;
    }
    $("ovmsg").textContent = msg;
    const errEl = $("ovErr");
    if (opts.error) {
      errEl.textContent = opts.error;
      errEl.classList.remove("hidden");
    } else {
      errEl.classList.add("hidden");
    }
    $("pinRow").classList.toggle("hidden", mode !== "pin");
    $("nickRow").classList.toggle("hidden", mode === "reload");
    setIconUi(
      $("ovbtn"),
      mode === "reload" ? "rotate-cw" : (mode === "pin" ? "lock" : "play"),
      mode === "reload" ? "Reload" : (mode === "pin" ? "Unlock & Join" : "Join")
    );
    ovMode = mode;
    ov.classList.remove("off");
    $("spin").classList.remove("on");
  }

  $("ovbtn").onclick = () => {
    const nick = $("nickInput").value.trim();
    if (nick) localStorage.setItem("wt_nick", nick);
    if (ovMode === "join") join();
    else if (ovMode === "pin") submitPin();
    else location.reload();
  };

  $("pinInput").addEventListener("keydown", e => {
    if (e.key === "Enter" && ovMode === "pin") submitPin();
  });

  function submitPin() {
    const pin = $("pinInput").value.trim();
    const nick = $("nickInput").value.trim();
    if (nick) localStorage.setItem("wt_nick", nick);
    send({ type: "auth", pin, name: nick });
  }

  // ---------- auto-hide controls ----------
  function showBar() {
    stage.classList.remove("hide");
    clearTimeout(hideT);
    if (!joined || paused || dragging || overBar || currentMode !== "playing") return;
    hideT = setTimeout(() => stage.classList.add("hide"), 3000);
  }
  function hideBar() {
    if (!joined || paused || dragging || overBar || currentMode !== "playing") return;
    clearTimeout(hideT);
    stage.classList.add("hide");
  }
  stage.addEventListener("pointermove", e => { if (e.pointerType === "mouse") showBar(); });
  $("bar").addEventListener("pointerdown", showBar);
  $("bar").addEventListener("pointerenter", () => { overBar = true; showBar(); });
  $("bar").addEventListener("pointerleave", () => { overBar = false; showBar(); });
  $("bar").addEventListener("click", e => { const b = e.target.closest("button"); if (b) b.blur(); });

  // ---------- playback position ----------
  function estPos() {
    const now = Date.now();
    let p;
    if (seekTarget !== null && now - seekTargetAt < 800)
      p = seekTarget + (paused ? 0 : (now - seekTargetAt) / 1000);
    else
      p = lastPos + (paused ? 0 : (now - lastPosAt) / 1000);
    p = Math.max(0, p);
    return duration ? Math.min(p, duration) : p;
  }

  function updateUI(t) {
    $("cur").textContent = fmt(t);
    $("dur").textContent = fmt(duration);
    if (!dragging) { $("seek").value = t; setFill($("seek")); }
  }

  setInterval(() => {
    if (joined && gotState && currentMode === "playing") updateUI(estPos());
    if (currentMode === "scheduled" && scheduledAt) {
      const rem = Math.max(0, Math.ceil(scheduledAt - Date.now() / 1000));
      $("lobbySub").textContent = "Starts in " + fmt(rem);
    }
  }, 250);

  // ---------- host / open controls ----------
  function control(o) {
    if (currentMode !== "playing") return false;
    if (!canControl) { toast("Only the host can control playback"); return false; }
    send(Object.assign({ type: "control" }, o));
    return true;
  }
  function togglePlay() { control({ action: paused ? "play" : "pause" }); }
  function seekTo(t) {
    const maxSeek = duration > 0 ? Math.max(0, duration - Math.min(0.25, duration * 0.1)) : Math.max(0, t);
    t = Math.min(Math.max(0, t), maxSeek);
    if (!control({ action: "seek", t })) return;
    seekTarget = t; seekTargetAt = Date.now();
    lastPos = t; lastPosAt = Date.now();
    updateUI(t);
  }
  function skip(d) {
    if (currentMode !== "playing") return;
    if (!canControl) { toast("Only the host can control playback"); return; }
    seekTo(estPos() + d);
    flash(d < 0 ? "⏪ " + (-d) + "s" : "⏩ " + d + "s", d < 0 ? "l" : "r");
  }

  $("pp").onclick = togglePlay;
  $("bigplay").onclick = togglePlay;
  $("back").onclick = () => skip(-10);
  $("fwd").onclick = () => skip(10);
  $("seekrow").addEventListener("pointerdown", () => {
    if (currentMode === "playing" && !canControl) toast("Only the host can control playback");
  });
  $("seek").oninput = () => {
    dragging = true;
    $("cur").textContent = fmt($("seek").value);
    setFill($("seek"));
    showBar();
  };
  $("seek").onchange = () => {
    dragging = false;
    seekTo(parseFloat($("seek").value));
    $("seek").blur();
    showBar();
  };

  // ---------- volume (local to each viewer) ----------
  function updVol() {
    setIconUi($("mute"), (v.muted || v.volume === 0) ? "volume-x" : (v.volume < 0.5 ? "volume-1" : "volume-2"));
    $("vol").value = v.muted ? 0 : v.volume;
    setFill($("vol"));
  }
  $("mute").onclick = () => { v.muted = !v.muted; if (!v.muted && v.volume === 0) v.volume = 0.5; updVol(); };
  $("vol").oninput = () => { v.volume = parseFloat($("vol").value); v.muted = v.volume === 0; updVol(); };
  $("vol").onchange = () => $("vol").blur();
  updVol();

  // ---------- subtitles toggle ----------
  let lastSubText = "";
  function renderSubtitle() {
    const el = $("subs");
    if (subsEnabled && lastSubText && currentMode === "playing") {
      el.textContent = lastSubText;
      el.classList.remove("hidden");
    } else {
      el.textContent = "";
      el.classList.add("hidden");
    }
    $("cc").classList.toggle("active", subsEnabled && hasSubtitles);
  }
  $("cc").onclick = () => {
    subsEnabled = !subsEnabled;
    renderSubtitle();
    toast(subsEnabled ? "Subtitles on" : "Subtitles off");
  };

  // ---------- nickname editor ----------
  $("nickBtn").onclick = () => {
    $("nickModalInput").value = $("nickText").textContent || "";
    $("nickModal").classList.remove("hidden");
    setTimeout(() => { $("nickModalInput").focus(); $("nickModalInput").select(); }, 20);
  };
  $("nickCancelBtn").onclick = () => $("nickModal").classList.add("hidden");
  $("nickModal").onclick = e => {
    if (e.target === $("nickModal")) $("nickModal").classList.add("hidden");
  };
  $("nickForm").addEventListener("submit", e => {
    e.preventDefault();
    const clean = ($("nickModalInput").value || "").trim().slice(0, 32);
    $("nickModal").classList.add("hidden");
    if (clean) {
      localStorage.setItem("wt_nick", clean);
      send({ type: "set_name", name: clean });
      toast("Nickname updated");
    }
  });

  // ---------- chat & reactions ----------
  $("chatToggle").onclick = () => $("chatDrawer").classList.toggle("hidden");
  $("chatClose").onclick = () => $("chatDrawer").classList.add("hidden");
  $("chatForm").addEventListener("submit", e => {
    e.preventDefault();
    const val = $("chatInput").value.trim();
    if (!val) return;
    send({ type: "chat", text: val });
    $("chatInput").value = "";
  });
  document.querySelectorAll(".react-btn").forEach(btn => {
    btn.addEventListener("click", () => send({ type: "reaction", emoji: btn.dataset.emoji }));
  });

  function appendChat(m) {
    const row = document.createElement("div");
    row.className = "chat-msg" + (m.is_host ? " host-msg" : "");
    if (m.is_host) {
      const badge = document.createElement("span");
      badge.className = "chat-host-tag";
      badge.textContent = "HOST";
      row.appendChild(badge);
    }
    const author = document.createElement("b");
    author.textContent = m.name || "Viewer";
    const body = document.createElement("span");
    body.textContent = m.text || "";
    row.appendChild(author);
    row.appendChild(body);
    const list = $("chatList");
    list.appendChild(row);
    while (list.children.length > 60) list.removeChild(list.firstChild);
    list.scrollTop = list.scrollHeight;
  }

  function spawnReaction(emoji) {
    const el = document.createElement("div");
    el.className = "float-react";
    el.textContent = emoji;
    el.style.left = (15 + Math.random() * 70) + "%";
    $("reactionsLayer").appendChild(el);
    setTimeout(() => el.remove(), 2300);
  }

  // ---------- fullscreen, picture-in-picture, wake lock ----------
  function toggleFs() {
    const st = stage;
    if (document.fullscreenElement || document.webkitFullscreenElement) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    } else if (st.requestFullscreen) st.requestFullscreen();
    else if (st.webkitRequestFullscreen) st.webkitRequestFullscreen();
    else if (v.webkitEnterFullscreen) v.webkitEnterFullscreen();
  }
  function onFsChange() {
    showBar();
    try {
      const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
      if (screen.orientation && screen.orientation.lock) {
        if (fsEl && matchMedia("(pointer:coarse)").matches && v.videoWidth >= v.videoHeight)
          screen.orientation.lock("landscape").catch(() => {});
        else if (!fsEl) screen.orientation.unlock();
      }
    } catch (_) {}
  }
  document.addEventListener("fullscreenchange", onFsChange);
  document.addEventListener("webkitfullscreenchange", onFsChange);
  $("fs").onclick = toggleFs;
  if (!document.pictureInPictureEnabled) $("pip").style.display = "none";
  $("pip").onclick = async () => {
    try {
      if (document.pictureInPictureElement) await document.exitPictureInPicture();
      else await v.requestPictureInPicture();
    } catch (_) { toast("Picture-in-picture is not available"); }
  };
  async function lockScreen() {
    try { if ("wakeLock" in navigator) wl = await navigator.wakeLock.request("screen"); } catch (_) {}
  }
  document.addEventListener("visibilitychange", () => {
    if (joined && document.visibilityState === "visible") lockScreen();
  });

  // ---------- gestures ----------
  $("tap").addEventListener("contextmenu", e => e.preventDefault());
  $("tap").addEventListener("pointerup", e => {
    if (!joined) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    const now = Date.now(), r = $("tap").getBoundingClientRect(), x = (e.clientX - r.left) / r.width;
    if (now - lastTap < 300) {
      clearTimeout(tapT);
      if (e.pointerType === "mouse") { lastTap = 0; toggleFs(); }
      else if (x < 0.33) { lastTap = now; skip(-10); }
      else if (x > 0.67) { lastTap = now; skip(10); }
      else { lastTap = 0; toggleFs(); }
    } else {
      lastTap = now;
      tapT = setTimeout(() => {
        if (e.pointerType === "mouse") { togglePlay(); showBar(); }
        else if (stage.classList.contains("hide") || paused) showBar();
        else hideBar();
      }, 300);
    }
  });

  // ---------- keyboard shortcuts ----------
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && !$("nickModal").classList.contains("hidden")) {
      $("nickModal").classList.add("hidden");
      return;
    }
    if (!joined || e.ctrlKey || e.metaKey || e.altKey) return;
    const tag = e.target && e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA") return;
    if (e.target === $("seek") || e.target === $("vol")) return;
    showBar();
    const k = e.key;
    let used = true;
    if (k === " " || k === "k" || k === "K") togglePlay();
    else if (k === "ArrowLeft") skip(-5);
    else if (k === "ArrowRight") skip(5);
    else if (k === "j" || k === "J") skip(-10);
    else if (k === "l" || k === "L") skip(10);
    else if (k === "ArrowUp" || k === "ArrowDown") {
      v.muted = false;
      v.volume = Math.min(1, Math.max(0, v.volume + (k === "ArrowUp" ? 0.1 : -0.1)));
      updVol();
      flash("Vol " + Math.round(v.volume * 100) + "%", "c");
    }
    else if (k === "m" || k === "M") $("mute").click();
    else if (k === "f" || k === "F") toggleFs();
    else if (k === "c" || k === "C") { if (hasSubtitles) $("cc").click(); }
    else if (k.length === 1 && k >= "0" && k <= "9") seekTo(duration * Number(k) / 10);
    else used = false;
    if (used) e.preventDefault();
  });

  // ---------- server state ----------
  function applyState(m) {
    const wasHost = isHost, wasPaused = paused;
    currentMode = m.mode || "lobby";
    duration = m.duration || 0;
    isHost = Boolean(m.host);
    canControl = Boolean(m.can_control);
    paused = Boolean(m.paused);
    hasVideo = Boolean(m.has_video);
    hasSubtitles = Boolean(m.has_subtitles);
    scheduledAt = m.scheduled_at || null;
    lastPos = m.pos || 0;
    lastPosAt = Date.now();

    // Ensure overlay closes once authorized & receiving state
    setOverlay(null);
    stage.classList.add("joined");
    stage.classList.toggle("has-media", currentMode === "playing");
    stage.classList.toggle("paused", paused);

    // Lobby vs audio-only vs video
    const inLobby = currentMode !== "playing";
    $("lobby").classList.toggle("hidden", !inLobby);
    if (inLobby) {
      $("spin").classList.remove("on");
      $("lobbyMsg").textContent = currentMode === "scheduled"
        ? "Stream starts soon…"
        : "Waiting for the host to start…";
      if (currentMode !== "scheduled") $("lobbySub").textContent = "";
    }
    $("audioCard").classList.toggle("hidden", inLobby || hasVideo);
    $("audioTitle").textContent = m.title || "";
    if (!inLobby && !hasVideo) $("spin").classList.remove("on");

    $("title").textContent = m.title || "";
    $("seek").max = duration || 100;
    $("seek").disabled = !canControl || inLobby;
    setIconUi($("pp"), paused ? "play" : "pause");
    for (const id of ["pp", "back", "fwd", "bigplay"]) {
      $(id).classList.toggle("ro", !canControl || inLobby);
    }

    const roleEl = $("role");
    roleEl.textContent = isHost ? "HOST" : "VIEWER";
    roleEl.classList.toggle("is-host", isHost);
    $("openCtrlBadge").classList.toggle("hidden", isHost || !m.everyone_control);
    $("nickText").textContent = m.name || "Guest";
    setIconUi($("viewers"), "users", String(m.viewers || 1));

    $("cc").classList.toggle("hidden", !hasSubtitles);
    $("chatToggle").classList.toggle("hidden", !m.chat_enabled);
    if (!m.chat_enabled) $("chatDrawer").classList.add("hidden");

    if (gotState && isHost && !wasHost) toast("You are now the host");
    else if (gotState && !isHost && wasHost) {
      toast(m.host_reason === "admin_took" ? "Admin took host" : "Another viewer is now host");
    }

    gotState = true;
    renderSubtitle();
    updateUI(estPos());
    if (wasPaused !== paused || inLobby) showBar();
  }

  // ---------- connect ----------
  ["playing", "loadeddata", "resize"].forEach(ev =>
    v.addEventListener(ev, () => $("spin").classList.remove("on"))
  );

  async function join() {
    setOverlay(null);
    joined = true;
    stage.classList.add("joined");
    $("spin").classList.add("on");
    showBar();
    lockScreen();

    try {
      const nick = $("nickInput").value.trim();
      const params = new URLSearchParams();
      if (nick) params.set("name", nick);
      if (urlPin) params.set("pin", urlPin);
      const qStr = params.toString() ? "?" + params.toString() : "";

      let terminalOverlay = false;
      ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws" + qStr);
      ws.onclose = () => { if (!terminalOverlay) setOverlay("Connection lost", "reload"); };
      await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });

      pc = new RTCPeerConnection();
      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: "recvonly" });
      const stream = new MediaStream();
      v.srcObject = stream;
      pc.ontrack = ev => { stream.addTrack(ev.track); v.play().catch(() => {}); };
      pc.onconnectionstatechange = () => {
        if (pc.connectionState === "failed") setOverlay("Connection failed", "reload");
      };

      let offerSent = false;
      async function sendOfferOnce() {
        if (offerSent) return;
        offerSent = true;
        await pc.setLocalDescription(await pc.createOffer());
        await new Promise(r => {
          if (pc.iceGatheringState === "complete") return r();
          pc.onicegatheringstatechange = () => pc.iceGatheringState === "complete" && r();
        });
        send({ type: "offer", sdp: pc.localDescription.sdp });
      }

      ws.onmessage = async e => {
        const m = JSON.parse(e.data);
        if (m.type === "auth_required") {
          setOverlay("Enter Room PIN", "pin", { error: m.error || "" });
        } else if (m.type === "error" || m.type === "kicked") {
          terminalOverlay = true;
          setOverlay(m.message || m.reason || "Disconnected", "reload");
        } else if (m.type === "answer") {
          await pc.setRemoteDescription({ type: "answer", sdp: m.sdp });
        } else if (m.type === "state") {
          applyState(m);
          await sendOfferOnce();
        } else if (m.type === "subtitle") {
          lastSubText = m.text || "";
          renderSubtitle();
        } else if (m.type === "chat") {
          appendChat(m);
        } else if (m.type === "chat_cleared") {
          $("chatList").textContent = "";
        } else if (m.type === "chat_error") {
          toast(m.message || "Chat is currently unavailable");
        } else if (m.type === "reaction") {
          spawnReaction(m.emoji || "❤️");
        }
      };
    } catch (err) {
      setOverlay("Could not connect to the server", "reload");
    }
  }
})();
