(() => {
  "use strict";

  const $ = id => document.getElementById(id);

  if (location.search.includes("token=")) {
    try { history.replaceState(null, "", "/"); } catch {}
  }

  let CSRF_TOKEN = "";
  let bootstrap = null;
  let adminWs = null;
  let appMode = "local"; // "local" | "remote"
  let isFullscreen = false;

  // -------- Local WebRTC Preview --------
  let previewWs = null;
  let previewPc = null;
  let previewStream = null;
  let previewReconnectTimer = null;
  let draggingSeek = false;
  let previewMutedPref = localStorage.getItem("wt_local_muted") === "true";
  let previewVolPref = Math.max(0, Math.min(1, parseFloat(localStorage.getItem("wt_local_vol") ?? "1") || 1));

  // -------- Remote Watch Stream --------
  let remoteWs = null;
  let remotePc = null;
  let remoteStream = null;
  let remoteCanControl = false;
  let remotePaused = false;
  let remoteDuration = 0;
  let remoteLastPos = 0;
  let remoteLastPosAt = 0;
  let remoteSeekTarget = null;
  let remoteSeekTargetAt = 0;
  let remoteDragging = false;
  let remoteInLobby = true;
  let remoteSubEnabled = true;
  let remoteCurrentSub = "";
  let remoteVolPref = Math.max(0, Math.min(1, parseFloat(localStorage.getItem("wt_watch_vol") ?? "1") || 1));
  let remoteMutedPref = localStorage.getItem("wt_watch_muted") === "true";

  // -------- UI State --------
  let dragSourceId = null;
  let renameTargetId = null;
  let renameTargetName = "";
  let openViewerMenuId = null;
  const viewerRowCache = new Map();

  // ---------------- Core Helpers ----------------
  async function api(path, method = "GET", body = null) {
    const headers = { Accept: "application/json" };
    if (method !== "GET" && method !== "HEAD" && CSRF_TOKEN) {
      headers["X-CSRF-Token"] = CSRF_TOKEN;
    }
    const opts = { method, headers, credentials: "same-origin" };
    if (body !== null) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(path, opts);
    const txt = await r.text();
    let data = {};
    try { data = txt ? JSON.parse(txt) : {}; } catch {}
    if (!r.ok) {
      throw new Error(data.error || data.message || ("HTTP " + r.status));
    }
    return data;
  }

  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    const pad = n => String(n).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }

  function toast(level, message) {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = "toast " + (level || "info");
    el.textContent = String(message || "").replace(/!/g, "");
    stack.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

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
    if (textStr) el.appendChild(document.createTextNode(textStr));
    renderLucide(el);
  }

  renderLucide(document);

  // ---------------- Popover & Overlay Manager ----------------
  function closePopovers(except = null) {
    if (except !== "file") {
      $("fileMenuDropdown").classList.add("hidden");
      $("btnFileMenu").setAttribute("aria-expanded", "false");
    }
    if (except !== "invite") {
      $("invitePopover").classList.add("hidden");
      $("btnInvite").setAttribute("aria-expanded", "false");
    }
    if (except !== "tracks") {
      $("tracksPopover").classList.add("hidden");
      $("btnTracksPopover").setAttribute("aria-expanded", "false");
    }
    if (except !== "viewerMenu") {
      openViewerMenuId = null;
      document.querySelectorAll(".viewer-menu-popover").forEach(m => m.classList.add("hidden"));
    }
  }

  document.addEventListener("click", e => {
    if (!e.target.closest(".file-menu-wrap") && !e.target.closest(".invite-anchor")
        && !e.target.closest(".tracks-anchor") && !e.target.closest(".viewer-menu-wrap")) {
      closePopovers();
    }
  });

  // ---------------- Frameless Title Bar Window Controls ----------------
  function pyBridge() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  $("btnWinMin").onclick = () => {
    const bridge = pyBridge();
    if (bridge && bridge.minimize_window) bridge.minimize_window();
    else toast("info", "Minimize works in the desktop window.");
  };
  $("btnWinMax").onclick = () => {
    const bridge = pyBridge();
    if (bridge && bridge.toggle_maximize_window) bridge.toggle_maximize_window();
    else setFullscreen(!isFullscreen);
  };
  $("btnWinClose").onclick = () => {
    const bridge = pyBridge();
    if (bridge && bridge.close_window) bridge.close_window();
    else toast("info", "Close this tab to exit browser view.");
  };

  // Native Win32 titlebar drag (avoids pywebview mousemove IPC lag) + double-click maximize
  (() => {
    const tbDrag = $("tbDrag");
    if (!tbDrag) return;
    let dragPending = null;
    const stopPending = () => {
      if (!dragPending) return;
      window.removeEventListener("mousemove", onDragMove);
      window.removeEventListener("mouseup", stopPending);
      window.removeEventListener("blur", stopPending);
      dragPending = null;
    };
    const onDragMove = ev => {
      if (!dragPending || (ev.buttons & 1) !== 1 || isFullscreen) {
        stopPending();
        return;
      }
      if (Math.abs(ev.screenX - dragPending.sx) >= 3 || Math.abs(ev.screenY - dragPending.sy) >= 3) {
        stopPending();
        const bridge = pyBridge();
        if (bridge && bridge.start_window_drag) bridge.start_window_drag();
      }
    };
    tbDrag.addEventListener("mousedown", ev => {
      if (ev.button !== 0 || isFullscreen) return;
      stopPending();
      dragPending = { sx: ev.screenX, sy: ev.screenY };
      window.addEventListener("mousemove", onDragMove);
      window.addEventListener("mouseup", stopPending);
      window.addEventListener("blur", stopPending);
    });
    tbDrag.addEventListener("dblclick", () => {
      stopPending();
      const bridge = pyBridge();
      if (bridge && bridge.toggle_maximize_window) bridge.toggle_maximize_window();
      else setFullscreen(!isFullscreen);
    });
  })();

  $("btnFileMenu").onclick = e => {
    e.stopPropagation();
    const menu = $("fileMenuDropdown");
    const open = menu.classList.contains("hidden");
    closePopovers(open ? "file" : null);
    menu.classList.toggle("hidden", !open);
    $("btnFileMenu").setAttribute("aria-expanded", String(open));
  };

  // ---------------- Auto-Hiding Stage Overlay Controls (3s Inactivity) ----------------
  let hudHideTimer = null;
  let lastHudAliveAt = 0;
  function _hudState() {
    const active = appMode === "remote"
      ? !remoteInLobby
      : Boolean(bootstrap?.playback?.mode === "playing");
    const paused = appMode === "remote" ? remotePaused : Boolean(bootstrap?.playback?.paused);
    const tracksOpen = !$("tracksPopover").classList.contains("hidden");
    const scrubbing = draggingSeek || remoteDragging;
    return { active, paused, tracksOpen, scrubbing };
  }

  function keepStageHudAlive(fromPointerMove = false) {
    const stage = $("localStage");
    const wasHidden = stage.classList.contains("hide-hud");
    const now = performance.now();
    if (fromPointerMove && !wasHidden && hudHideTimer !== null && now - lastHudAliveAt < 250) {
      return;
    }
    lastHudAliveAt = now;
    if (wasHidden) stage.classList.remove("hide-hud");
    clearTimeout(hudHideTimer);
    hudHideTimer = null;

    const { active, paused, tracksOpen, scrubbing } = _hudState();
    if (!active || paused || tracksOpen || scrubbing) return;

    hudHideTimer = setTimeout(() => {
      hudHideTimer = null;
      stage.classList.add("hide-hud");
    }, 3000);
  }

  function reconcileStageHudState() {
    const stage = $("localStage");
    const { active, paused, tracksOpen, scrubbing } = _hudState();
    if (!active || paused || tracksOpen || scrubbing) {
      clearTimeout(hudHideTimer);
      hudHideTimer = null;
      stage.classList.remove("hide-hud");
      return;
    }
    if (hudHideTimer === null && !stage.classList.contains("hide-hud")) {
      hudHideTimer = setTimeout(() => {
        hudHideTimer = null;
        stage.classList.add("hide-hud");
      }, 3000);
    }
  }

  const stageEl = $("localStage");
  stageEl.addEventListener("mousemove", () => keepStageHudAlive(true));
  stageEl.addEventListener("pointerdown", () => keepStageHudAlive(false));
  stageEl.addEventListener("mouseleave", () => {
    if (!isFullscreen) return;
    const { active, paused, tracksOpen, scrubbing } = _hudState();
    if (active && !paused && !tracksOpen && !scrubbing) {
      clearTimeout(hudHideTimer);
      hudHideTimer = null;
      stageEl.classList.add("hide-hud");
    }
  });

  async function setFullscreen(enabled) {
    const next = Boolean(enabled);
    isFullscreen = next;
    $("localStage").classList.toggle("is-fullscreen", next);
    document.body.classList.toggle("fs-active", next);
    setIconUi($("btnLocalFs"), next ? "minimize" : "maximize");
    setIconUi($("btnWatchFs"), next ? "minimize" : "maximize");

    try {
      const res = await api("/api/window/fullscreen", "POST", { enabled: next });
      if (!res.native) {
        if (next && !document.fullscreenElement && stageEl.requestFullscreen) {
          await stageEl.requestFullscreen().catch(() => {});
        } else if (!next && document.fullscreenElement && document.exitFullscreen) {
          await document.exitFullscreen().catch(() => {});
        }
      }
    } catch {
      if (next && !document.fullscreenElement && stageEl.requestFullscreen) {
        stageEl.requestFullscreen().catch(() => {});
      } else if (!next && document.fullscreenElement && document.exitFullscreen) {
        document.exitFullscreen().catch(() => {});
      }
    }
    keepStageHudAlive();
  }

  document.addEventListener("fullscreenchange", () => {
    if (!document.fullscreenElement && isFullscreen && !pyBridge()) {
      isFullscreen = false;
      $("localStage").classList.remove("is-fullscreen");
      document.body.classList.remove("fs-active");
      setIconUi($("btnLocalFs"), "maximize");
      setIconUi($("btnWatchFs"), "maximize");
    }
  });

  // ---------------- App Mode (Local Theater vs Joined Friend Stream) ----------------
  function syncStageVisibility() {
    const isLocal = appMode === "local";
    const isPlayingLocal = Boolean(bootstrap?.playback?.mode === "playing");
    $("previewLobby").classList.toggle("hidden", !isLocal || isPlayingLocal);
    $("localVideoBox").classList.toggle("hidden", !isLocal || !isPlayingLocal);
    $("watchStage").classList.toggle("hidden", isLocal);
    $("btnLeaveRemote").classList.toggle("hidden", isLocal);
    $("btnStopStream").classList.toggle("hidden", !isLocal);
    $("upNextStrip").classList.toggle("hidden", !isLocal);
    reconcileStageHudState();
  }

  async function setAppMode(mode) {
    if (mode !== "local" && mode !== "remote") return;
    appMode = mode;
    syncStageVisibility();
    if (mode === "remote") {
      const guests = bootstrap?.room?.viewer_count || 0;
      if (guests === 0 && bootstrap?.playback?.mode === "playing" && !bootstrap?.playback?.paused) {
        api("/api/control", "POST", { action: "pause" }).catch(() => {});
      }
      disconnectPreview();
    } else {
      ensurePreviewConnected();
    }
  }

  // ---------------- Side Panel & Narrow Viewport Rail ----------------
  function toggleSidePanel(forceExpand = null) {
    const panel = $("sidePanel");
    const narrow = window.innerWidth <= 1100;
    if (narrow) {
      const expand = forceExpand !== null ? forceExpand : !panel.classList.contains("is-expanded");
      panel.classList.toggle("is-expanded", expand);
    } else {
      const collapse = forceExpand !== null ? !forceExpand : !panel.classList.contains("is-collapsed");
      panel.classList.toggle("is-collapsed", collapse);
    }
  }

  $("btnToggleSidePanel").onclick = () => toggleSidePanel(null);
  $("btnCollapseSide").onclick = () => toggleSidePanel(false);
  $("railExpandBtn").onclick = () => toggleSidePanel(true);
  $("railViewersBtn").onclick = () => toggleSidePanel(true);
  $("railChatBtn").onclick = () => {
    toggleSidePanel(true);
    setTimeout(() => $("adminChatInput").focus(), 60);
  };

  // ---------------- Settings Slide-Over Drawer ----------------
  function openSettingsDrawer() {
    closePopovers();
    $("settingsBackdrop").classList.remove("hidden");
    $("settingsDrawer").classList.remove("hidden");
    drawSparkline(bootstrap?.stats_history || []);
  }
  function closeSettingsDrawer() {
    $("settingsBackdrop").classList.add("hidden");
    $("settingsDrawer").classList.add("hidden");
  }
  $("btnOpenSettings").onclick = openSettingsDrawer;
  $("btnCloseSettings").onclick = closeSettingsDrawer;
  $("settingsBackdrop").onclick = closeSettingsDrawer;

  // ---------------- Shared Chat & Reactions ----------------
  function appendChatMsg(listEl, m) {
    const row = document.createElement("div");
    row.className = "chat-msg" + (m.is_host ? " host-msg" : "");
    if (m.is_host) {
      const badge = document.createElement("span");
      badge.className = "chat-host-tag";
      badge.textContent = "HOST";
      row.appendChild(badge);
    }
    const b = document.createElement("b");
    b.textContent = m.name || "Viewer";
    const body = document.createElement("span");
    body.textContent = m.text || "";
    row.append(b, body);
    listEl.appendChild(row);
    while (listEl.children.length > 80) listEl.removeChild(listEl.firstChild);
    listEl.scrollTop = listEl.scrollHeight;
  }

  function spawnReaction(layerEl, emoji) {
    if (!layerEl) return;
    const el = document.createElement("span");
    el.className = "float-react";
    el.textContent = emoji || "";
    el.style.left = (15 + Math.random() * 70) + "%";
    layerEl.appendChild(el);
    setTimeout(() => el.remove(), 2000);
  }

  function updateChatUiState() {
    const enabled = Boolean(bootstrap?.room?.chat_enabled);
    $("adminChatDisabledBox").classList.toggle("hidden", enabled);
    const count = $("adminChatList").children.length;
    $("chatEmptyHint").classList.toggle("hidden", count > 0);
  }

  function appendLocalChat(m) {
    appendChatMsg($("adminChatList"), m);
    updateChatUiState();
  }

  function renderAdminChat() {
    $("adminChatList").textContent = "";
    (bootstrap?.chat_history || []).forEach(appendLocalChat);
    updateChatUiState();
  }

  // ---------------- WebRTC Local Preview ----------------
  function applyLocalVolumeUi() {
    const v = $("previewVideo");
    v.volume = previewVolPref;
    v.muted = previewMutedPref;
    $("volLocal").value = String(previewMutedPref ? 0 : previewVolPref);
    setIconUi($("btnPreviewMute"), (previewMutedPref || previewVolPref === 0) ? "volume-x" : "volume-2");
  }

  async function playVideoGracefully(videoEl, isUserMutedFn, onFallbackMute) {
    try {
      videoEl.muted = isUserMutedFn();
      await videoEl.play();
    } catch {
      videoEl.muted = true;
      onFallbackMute();
      try { await videoEl.play(); } catch {}
    }
  }

  function disconnectPreview() {
    if (previewReconnectTimer) { clearTimeout(previewReconnectTimer); previewReconnectTimer = null; }
    try { if (previewPc) previewPc.close(); } catch {}
    try { if (previewWs) previewWs.close(); } catch {}
    previewPc = null;
    previewWs = null;
    previewStream = null;
    $("previewVideo").srcObject = null;
  }

  function ensurePreviewConnected() {
    if (appMode !== "local") return;
    if (previewWs && (previewWs.readyState === 0 || previewWs.readyState === 1)) return;
    connectPreview();
  }

  async function sendRtcOffer(pc, ws) {
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise(resolve => {
      if (pc.iceGatheringState === "complete") return resolve();
      const timer = setTimeout(resolve, 1500);
      pc.onicegatheringstatechange = () => {
        if (pc.iceGatheringState === "complete") {
          clearTimeout(timer);
          resolve();
        }
      };
    });
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({ type: "offer", sdp: pc.localDescription.sdp }));
    }
  }

  function connectPreview() {
    if (appMode !== "local") return;
    disconnectPreview();
    const wsProto = location.protocol === "https:" ? "wss://" : "ws://";
    const ws = new WebSocket(wsProto + location.host + "/admin/preview-ws");
    previewWs = ws;
    previewStream = new MediaStream();

    const v = $("previewVideo");
    applyLocalVolumeUi();
    v.srcObject = previewStream;

    const pc = new RTCPeerConnection();
    previewPc = pc;
    pc.addTransceiver("video", { direction: "recvonly" });
    pc.addTransceiver("audio", { direction: "recvonly" });

    pc.ontrack = ev => {
      if (!previewStream.getTracks().some(t => t.id === ev.track.id)) {
        previewStream.addTrack(ev.track);
      }
      playVideoGracefully(
        v,
        () => previewMutedPref,
        () => {
          previewMutedPref = true;
          applyLocalVolumeUi();
          toast("info", "Click the speaker icon to unmute audio.");
        }
      );
    };

    let offerSent = false;
    ws.onmessage = async ev => {
      if (previewWs !== ws) return;
      const m = JSON.parse(ev.data);
      if (m.type === "state" && !offerSent) {
        offerSent = true;
        await sendRtcOffer(pc, ws);
      } else if (m.type === "answer") {
        await pc.setRemoteDescription({ type: "answer", sdp: m.sdp });
      }
    };

    ws.onclose = () => {
      if (previewWs !== ws) return;
      previewReconnectTimer = setTimeout(() => {
        if (appMode === "local") connectPreview();
      }, 2200);
    };
  }

  // ---------------- Admin WebSocket ----------------
  function openAdminWs() {
    const wsProto = location.protocol === "https:" ? "wss://" : "ws://";
    adminWs = new WebSocket(wsProto + location.host + "/admin/ws");
    adminWs.onmessage = ev => {
      const msg = JSON.parse(ev.data);
      handleAdminEvent(msg.type, msg.data);
    };
    adminWs.onclose = () => setTimeout(openAdminWs, 1500);
  }

  function handleAdminEvent(type, data) {
    if (type === "bootstrap") {
      bootstrap = data;
      CSRF_TOKEN = data.csrf_token || CSRF_TOKEN;
      renderAll();
      return;
    }
    if (!bootstrap) return;
    if (type === "state") {
      bootstrap.playback = data.playback;
      bootstrap.room = data.room;
      renderPlayback();
      renderRoom();
    } else if (type === "playlist") {
      bootstrap.playlist = data;
      renderPlaylist();
    } else if (type === "media_updated") {
      bootstrap.playlist = data.playlist || bootstrap.playlist;
      bootstrap.recent = data.recent || bootstrap.recent;
      renderPlaylist();
      renderEmptyRecent();
      renderLibraryModal();
    } else if (type === "library_updated") {
      bootstrap.config.library_folders = data.folders || [];
      bootstrap.library = data.library || [];
      renderLibraryModal();
      if (data.open_library) openLibraryModal();
    } else if (type === "netinfo") {
      bootstrap.netinfo = data;
      renderInvitePopover();
      renderFirewall();
    } else if (type === "firewall") {
      bootstrap.firewall = data;
      renderFirewall();
    } else if (type === "subtitle") {
      const subEl = $("previewSub");
      if (data && data.text) {
        subEl.textContent = data.text;
        subEl.classList.remove("hidden");
      } else {
        subEl.textContent = "";
        subEl.classList.add("hidden");
      }
    } else if (type === "telemetry") {
      bootstrap.stats_history = data.history || [];
      if (data.current) renderTelemetry(data.current);
      if (bootstrap.room && Array.isArray(data.viewers)) {
        bootstrap.room.viewers = data.viewers;
        renderViewers(data.viewers, bootstrap.room.host_policy === "admin");
      }
    } else if (type === "log") {
      bootstrap.logs = [...(bootstrap.logs || []), data].slice(-150);
      appendLogRow(data);
    } else if (type === "remote_streams") {
      bootstrap.config.recent_streams = data || [];
      renderRecentStreams();
    } else if (type === "config_updated") {
      bootstrap.config = data.config;
      if (data.gpu) bootstrap.gpu = data.gpu;
      renderConfigForm();
      renderInvitePopover();
      if (data.restart_required) toast("warn", "Restart VYROX to apply port or network changes.");
    } else if (type === "chat") {
      bootstrap.chat_history = [...(bootstrap.chat_history || []), data].slice(-80);
      appendLocalChat(data);
    } else if (type === "reaction") {
      spawnReaction($("localReactionsLayer"), data?.emoji || "");
    } else if (type === "chat_cleared") {
      bootstrap.chat_history = [];
      $("adminChatList").textContent = "";
      updateChatUiState();
    } else if (type === "focus_player") {
      if (appMode !== "local") setAppMode("local");
    } else if (type === "download_progress") {
      if (data && data.id) {
        upsertDownloadJob(data);
        renderDownloadJobs();
      }
    } else if (type === "toast") {
      toast(data.level, data.message);
    }
  }

  // ---------------- Renderers ----------------
  function renderAll() {
    if (!bootstrap) return;
    renderBanners();
    renderPlayback();
    renderPlaylist();
    renderRoom();
    renderInvitePopover();
    renderFirewall();
    renderEmptyRecent();
    renderLibraryModal();
    renderConfigForm();
    renderLogs();
    renderAdminChat();
    renderRecentStreams();
    (bootstrap.downloads || []).forEach(upsertDownloadJob);
    if (bootstrap.download_dir) $("lblDlFolder").textContent = bootstrap.download_dir;
    renderDownloadJobs();
    const lastStat = (bootstrap.stats_history || []).slice(-1)[0];
    if (lastStat) renderTelemetry(lastStat);
    if (bootstrap.first_run) openWelcomeModal();
  }

  function renderBanners() {
    const portB = $("portBanner");
    if (bootstrap.viewer_port_error) {
      portB.classList.remove("hidden");
      $("portBannerText").textContent = bootstrap.viewer_port_error;
      const btn = $("btnUseSuggestedPort");
      if (bootstrap.suggested_port) {
        btn.classList.remove("hidden");
        btn.textContent = "Switch to port " + bootstrap.suggested_port;
      } else {
        btn.classList.add("hidden");
      }
    } else {
      portB.classList.add("hidden");
    }

    const resB = $("resumeBanner");
    if (bootstrap.resume_offer && bootstrap.playback.mode === "lobby") {
      resB.classList.remove("hidden");
      $("resumeBannerText").textContent =
        `Resume "${bootstrap.resume_offer.title}" at ${fmtTime(bootstrap.resume_offer.position)}`;
    } else {
      resB.classList.add("hidden");
    }
  }

  let lastBadgeCls = "";
  let lastBadgeTxt = "";
  let lastNowTitle = "";
  let lastNowMeta = "";
  let lastDurTxt = "";
  let lastAudioKey = "";
  let lastSubKey = "";
  let lastRoleKey = "";

  function renderPlayback() {
    const pb = bootstrap.playback;
    const guestCount = bootstrap.room?.viewer_count || 0;
    const isPlaying = pb.mode === "playing";
    const isScheduled = pb.mode === "scheduled";

    let badgeCls = "status-badge";
    let badgeTxt = "Idle";
    if (bootstrap.viewer_port_error) {
      badgeCls = "status-badge err";
      badgeTxt = "Port conflict";
    } else if (isPlaying) {
      badgeCls = "status-badge live";
      badgeTxt = guestCount > 0 ? `Live, ${guestCount} watching` : (pb.paused ? "Paused" : "Live");
    } else if (isScheduled) {
      badgeCls = "status-badge warn";
      badgeTxt = "Scheduled";
    }
    if (badgeCls !== lastBadgeCls) {
      lastBadgeCls = badgeCls;
      $("statusBadge").className = badgeCls;
    }
    if (badgeTxt !== lastBadgeTxt) {
      lastBadgeTxt = badgeTxt;
      $("statusPill").textContent = badgeTxt;
    }

    syncStageVisibility();

    const cur = pb.current_item;
    const nextTitle = cur ? cur.title : "No media loaded";
    if (nextTitle !== lastNowTitle) {
      lastNowTitle = nextTitle;
      $("nowPlayingTitle").textContent = nextTitle;
      if (appMode === "local") {
        $("tbWindowTitle").textContent = cur ? `${cur.title} — VYROX` : "VYROX";
      }
    }

    const nextMeta = cur
      ? [
          cur.has_video && cur.width ? `${cur.width}x${cur.height}` : "Audio",
          cur.video_codec ? cur.video_codec.toUpperCase() : "",
          fmtTime(cur.duration),
        ].filter(Boolean).join(" · ")
      : "";
    if (nextMeta !== lastNowMeta) {
      lastNowMeta = nextMeta;
      $("nowPlayingMeta").textContent = nextMeta;
    }

    $("lblCur").textContent = fmtTime(pb.pos);
    const nextDur = fmtTime(pb.duration);
    if (nextDur !== lastDurTxt) {
      lastDurTxt = nextDur;
      $("lblDur").textContent = nextDur;
    }
    const seek = $("seekBar");
    const targetMax = String(pb.duration || 100);
    if (seek.max !== targetMax) seek.max = targetMax;
    if (!draggingSeek) seek.value = pb.pos || 0;

    const showPlay = !isPlaying || pb.paused;
    setIconUi($("btnPlayPause"), showPlay ? "play" : "pause");
    const wantAria = showPlay ? "Play" : "Pause";
    if ($("btnPlayPause").getAttribute("aria-label") !== wantAria) {
      $("btnPlayPause").setAttribute("aria-label", wantAria);
    }

    // Only rebuild track dropdowns when track options actually change (prevents closing open <select>)
    const selA = $("selAudio");
    const aTracks = cur?.audio_tracks || [];
    const audioKey = JSON.stringify(aTracks.map((tr, i) => [tr.index ?? i, tr.label]));
    if (audioKey !== lastAudioKey) {
      lastAudioKey = audioKey;
      selA.textContent = "";
      if (aTracks.length > 0) {
        aTracks.forEach((tr, i) => {
          const opt = document.createElement("option");
          opt.value = String(tr.index ?? i);
          opt.textContent = tr.label;
          selA.appendChild(opt);
        });
      } else {
        const opt = document.createElement("option");
        opt.textContent = "Default audio";
        selA.appendChild(opt);
      }
    }
    if (document.activeElement !== selA && aTracks.length > 0) {
      const wantA = String(pb.active_audio_idx ?? 0);
      if (selA.value !== wantA) selA.value = wantA;
    }

    const selS = $("selSubtitle");
    const sidecars = cur?.sidecar_subtitles || [];
    const embedded = (cur?.subtitle_tracks || []).filter(s => s.supported);
    const subKey = JSON.stringify([
      sidecars.map(s => [s.path, s.label]),
      embedded.map(s => [s.index, s.label]),
    ]);
    if (subKey !== lastSubKey) {
      lastSubKey = subKey;
      selS.textContent = "";
      const offOpt = document.createElement("option");
      offOpt.value = JSON.stringify({ source: "none" });
      offOpt.textContent = "Off";
      selS.appendChild(offOpt);
      sidecars.forEach(s => {
        const opt = document.createElement("option");
        opt.value = JSON.stringify({ source: "sidecar", path: s.path });
        opt.textContent = s.label;
        selS.appendChild(opt);
      });
      embedded.forEach(s => {
        const opt = document.createElement("option");
        opt.value = JSON.stringify({ source: "embedded", index: s.index });
        opt.textContent = s.label;
        selS.appendChild(opt);
      });
    }
    if (document.activeElement !== selS) {
      let wantSub = JSON.stringify({ source: "none" });
      if (pb.active_subtitle?.source === "sidecar" && pb.active_subtitle?.path) {
        wantSub = JSON.stringify({ source: "sidecar", path: pb.active_subtitle.path });
      } else if (pb.active_subtitle?.source === "embedded" && pb.active_subtitle?.index != null) {
        wantSub = JSON.stringify({ source: "embedded", index: pb.active_subtitle.index });
      }
      if (selS.value !== wantSub) selS.value = wantSub;
    }
  }

  function renderPlaylist() {
    const pl = bootstrap.playlist;
    $("playlistCount").textContent = String(pl.items.length);

    const loopBtn = $("btnLoop");
    const loopIcon = pl.loop_mode === "one" ? "repeat-1" : "repeat";
    setIconUi(loopBtn, loopIcon);
    loopBtn.classList.toggle("toggle-on", pl.loop_mode !== "off");
    loopBtn.title = pl.loop_mode === "one" ? "Loop one" : (pl.loop_mode === "all" ? "Loop all" : "Loop off");

    const shufBtn = $("btnShuffle");
    shufBtn.classList.toggle("toggle-on", Boolean(pl.shuffle));
    shufBtn.title = pl.shuffle ? "Shuffle on" : "Shuffle off";

    const rail = $("playlistStrip");
    rail.textContent = "";

    pl.items.forEach(item => {
      const tile = document.createElement("div");
      tile.className = "upnext-tile" + (item.id === pl.current_id ? " active" : "");
      tile.draggable = true;
      tile.dataset.id = item.id;
      tile.setAttribute("role", "listitem");
      tile.tabIndex = 0;

      tile.addEventListener("dragstart", () => { dragSourceId = item.id; });
      tile.addEventListener("dragover", e => { e.preventDefault(); tile.classList.add("drag-target"); });
      tile.addEventListener("dragleave", () => tile.classList.remove("drag-target"));
      tile.addEventListener("drop", async e => {
        e.preventDefault();
        tile.classList.remove("drag-target");
        if (!dragSourceId || dragSourceId === item.id) return;
        const ids = pl.items.map(x => x.id);
        const from = ids.indexOf(dragSourceId);
        const to = ids.indexOf(item.id);
        if (from < 0 || to < 0) return;
        ids.splice(from, 1);
        ids.splice(to, 0, dragSourceId);
        dragSourceId = null;
        await api("/api/playlist/reorder", "POST", { ids });
      });

      const thumb = document.createElement("div");
      thumb.className = "upnext-thumb";
      const img = document.createElement("img");
      img.alt = "";
      img.src = item.thumb_key ? ("/api/thumb?key=" + encodeURIComponent(item.thumb_key)) : "";

      const rmBtn = document.createElement("button");
      rmBtn.className = "upnext-rm";
      rmBtn.type = "button";
      rmBtn.setAttribute("aria-label", "Remove from queue");
      setIconUi(rmBtn, "x");
      rmBtn.onclick = e => {
        e.stopPropagation();
        api("/api/playlist/remove", "POST", { id: item.id });
      };

      const dur = document.createElement("span");
      dur.className = "recent-dur mono";
      dur.textContent = fmtTime(item.duration);

      thumb.append(img, dur, rmBtn);

      const name = document.createElement("div");
      name.className = "upnext-name";
      name.textContent = item.title;

      tile.append(thumb, name);
      tile.onclick = () => api("/api/playlist/play", "POST", { id: item.id });
      tile.onkeydown = e => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          api("/api/playlist/play", "POST", { id: item.id });
        }
      };
      rail.appendChild(tile);
    });

    // Dashed drop tile at the end of Up next
    const dropTile = document.createElement("button");
    dropTile.type = "button";
    dropTile.className = "upnext-drop-tile";
    dropTile.setAttribute("aria-label", "Add or drop media files");
    const plusIcon = document.createElement("i");
    plusIcon.setAttribute("data-lucide", "plus");
    const dropLbl = document.createElement("span");
    dropLbl.textContent = "Drop files or open";
    dropTile.append(plusIcon, dropLbl);
    dropTile.onclick = openNativeFileOrPrompt;
    renderLucide(dropTile);
    rail.appendChild(dropTile);
  }

  function initialsFor(name) {
    const clean = String(name || "V").trim();
    const parts = clean.split(/\s+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return clean.slice(0, 2).toUpperCase() || "V";
  }

  function qualityClassFor(rttMs) {
    if (rttMs == null) return "good";
    if (rttMs < 90) return "good";
    if (rttMs < 200) return "fair";
    return "poor";
  }

  function renderRoom() {
    const r = bootstrap.room;
    const badgeCount = r.viewer_count || 0;
    const badgeStr = String(badgeCount);
    if ($("viewerTabBadge").textContent !== badgeStr) $("viewerTabBadge").textContent = badgeStr;

    const rb = $("previewRoleBadge");
    const roleHidden = !r.admin_is_host && badgeCount === 0;
    const roleKey = `${roleHidden}|${Boolean(r.admin_is_host)}`;
    if (roleKey !== lastRoleKey) {
      lastRoleKey = roleKey;
      rb.classList.toggle("hidden", roleHidden);
      if (r.admin_is_host) {
        setIconUi(rb, "crown", "HOST");
      } else {
        rb.dataset.wtIcon = "";
        rb.dataset.wtText = "";
        rb.textContent = "SHARING";
      }
    }

    const becomeBtn = $("btnBecomeHost");
    becomeBtn.classList.toggle("hidden", badgeCount === 0 || Boolean(r.admin_is_host));

    document.querySelectorAll("#hostPolicySeg button").forEach(b => {
      b.classList.toggle("active", b.dataset.policy === r.host_policy);
    });

    $("chkEveryoneControl").checked = Boolean(r.let_everyone_control);
    $("chkPauseOnHostDc").checked = Boolean(r.pause_on_host_disconnect);
    $("chkRoomLock").checked = Boolean(r.locked);
    $("chkChatEnabled").checked = Boolean(r.chat_enabled);
    updateChatUiState();
    if (document.activeElement !== $("numMaxViewers")) {
      const maxStr = String(r.max_viewers || 12);
      if ($("numMaxViewers").value !== maxStr) $("numMaxViewers").value = maxStr;
    }

    $("chkPinEnabled").checked = Boolean(r.pin_enabled);
    $("chkIncludePin").checked = Boolean(r.include_pin_in_link);
    if (document.activeElement !== $("txtPinCode")) {
      $("txtPinCode").value = r.pin_code || "";
    }

    if (r.scheduled_at && document.activeElement !== $("dtSchedule")) {
      const d = new Date(r.scheduled_at * 1000);
      const iso = new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      $("dtSchedule").value = iso;
    }

    renderViewers(r.viewers || [], r.host_policy === "admin");
  }

  function renderViewers(viewers, isAdminOnly) {
    const list = $("viewersList");
    $("viewersEmpty").classList.toggle("hidden", viewers.length > 0);
    const activeIds = new Set(viewers.map(v => v.id));

    for (const [cid, rec] of Array.from(viewerRowCache.entries())) {
      if (!activeIds.has(cid)) {
        rec.row.remove();
        viewerRowCache.delete(cid);
      }
    }

    viewers.forEach(v => {
      let rec = viewerRowCache.get(v.id);
      if (!rec) {
        const row = document.createElement("div");
        row.className = "viewer-row";
        row.dataset.cid = v.id;

        const avatar = document.createElement("div");
        avatar.className = "viewer-avatar";

        const info = document.createElement("div");
        info.className = "viewer-info";
        const nameLine = document.createElement("div");
        nameLine.className = "viewer-name-line";
        const nameEl = document.createElement("span");
        nameEl.className = "viewer-name";
        const crown = document.createElement("span");
        crown.className = "crown-icon hidden";
        crown.title = "Host";
        setIconUi(crown, "crown");
        nameLine.append(nameEl, crown);

        const sub = document.createElement("div");
        sub.className = "viewer-sub";
        const dot = document.createElement("span");
        dot.className = "q-dot";
        const dev = document.createElement("span");
        sub.append(dot, dev);
        info.append(nameLine, sub);

        const menuWrap = document.createElement("div");
        menuWrap.className = "viewer-menu-wrap";
        const btnMore = document.createElement("button");
        btnMore.className = "btn icon-btn ghost compact";
        btnMore.type = "button";
        btnMore.setAttribute("aria-label", "Viewer actions");
        setIconUi(btnMore, "more-horizontal");

        const pop = document.createElement("div");
        pop.className = "popover viewer-menu-popover hidden";
        pop.setAttribute("role", "menu");

        const mkItem = (label, iconName, danger = false) => {
          const b = document.createElement("button");
          b.type = "button";
          b.className = "menu-item" + (danger ? " danger" : "");
          b.setAttribute("role", "menuitem");
          setIconUi(b, iconName, label);
          return b;
        };
        const btnHost = mkItem("Make host", "crown");
        const btnRen = mkItem("Rename", "pencil");
        const btnKick = mkItem("Kick", "user-minus", true);
        const btnBan = mkItem("Ban IP", "ban", true);
        pop.append(btnHost, btnRen, btnKick, btnBan);
        menuWrap.append(btnMore, pop);

        row.append(avatar, info, menuWrap);
        rec = {
          row, avatar, nameEl, crown, dot, dev, btnMore, pop, btnHost, btnRen, btnKick, btnBan,
          v, isAdminOnly,
        };
        btnMore.onclick = e => {
          e.stopPropagation();
          const show = openViewerMenuId !== rec.v.id;
          closePopovers(show ? "viewerMenu" : null);
          openViewerMenuId = show ? rec.v.id : null;
          rec.pop.classList.toggle("hidden", !show);
        };
        btnHost.onclick = () => {
          closePopovers();
          const curV = rec.v;
          if (rec.isAdminOnly) {
            toast("info", "Host policy is set to Only me in Settings.");
            return;
          }
          if (curV.is_host) {
            toast("info", `${curV.name || curV.id} is already host.`);
            return;
          }
          api("/api/host", "POST", { assign_id: curV.id });
        };
        btnRen.onclick = () => {
          closePopovers();
          openRenameModal(rec.v.id, rec.v.name || "");
        };
        btnKick.onclick = () => {
          closePopovers();
          api(`/api/clients/${rec.v.id}/kick`, "POST", {});
        };
        btnBan.onclick = () => {
          closePopovers();
          api(`/api/clients/${rec.v.id}/ban`, "POST", {});
        };
        viewerRowCache.set(v.id, rec);
      }

      rec.v = v;
      rec.isAdminOnly = isAdminOnly;
      const display = v.name || v.id;
      const initials = initialsFor(display);
      if (rec.avatar.textContent !== initials) rec.avatar.textContent = initials;
      rec.avatar.classList.toggle("is-host", Boolean(v.is_host));
      if (rec.nameEl.textContent !== display) rec.nameEl.textContent = display;
      rec.crown.classList.toggle("hidden", !v.is_host);

      const dotCls = "q-dot " + qualityClassFor(v.rtt_ms);
      if (rec.dot.className !== dotCls) rec.dot.className = dotCls;
      const rttTxt = v.rtt_ms != null ? `${Math.round(v.rtt_ms)} ms` : "";
      const devTxt = [v.device || v.ip, rttTxt].filter(Boolean).join(" · ");
      if (rec.dev.textContent !== devTxt) rec.dev.textContent = devTxt;

      rec.pop.classList.toggle("hidden", openViewerMenuId !== v.id);
    });

    // Only mutate list DOM order if membership or order actually changed
    const domIds = Array.from(list.children).map(el => el.dataset.cid);
    const wantIds = viewers.map(v => v.id);
    const sameOrder = domIds.length === wantIds.length && wantIds.every((id, idx) => domIds[idx] === id);
    if (!sameOrder) {
      wantIds.forEach(id => {
        const rec = viewerRowCache.get(id);
        if (rec) list.appendChild(rec.row);
      });
    }
  }

  function renderInvitePopover() {
    const net = bootstrap.netinfo;
    $("shareUrlInput").value = net.share_url || "";
    const stamp = Date.now();
    $("qrImage").src = "/api/qr.svg?t=" + stamp;
    $("qrModalImg").src = "/api/qr.svg?t=" + stamp;

    const sel = $("selAdapter");
    sel.textContent = "";
    (net.candidates || []).forEach(c => {
      const opt = document.createElement("option");
      opt.value = c.ip;
      const flags = [c.is_default_route ? "Active" : "", c.is_virtual ? "Virtual" : ""].filter(Boolean).join(", ");
      opt.textContent = `${c.adapter} — ${c.ip}${flags ? " (" + flags + ")" : ""}`;
      if (c.ip === net.active_host) opt.selected = true;
      sel.appendChild(opt);
    });
    if (document.activeElement !== $("txtManualHost")) {
      $("txtManualHost").value = net.manual_host || "";
    }
  }

  function renderFirewall() {
    const fw = bootstrap.firewall || {};
    const chip = $("fwBadge");
    const fixBtn = $("btnFixFirewall");
    if (!fw.supported || fw.packaged) {
      chip.className = "fw-chip ok";
      chip.textContent = fw.packaged ? "Store managed" : "Ready";
      fixBtn.classList.toggle("hidden", !fw.packaged);
      fixBtn.textContent = fw.packaged ? "Firewall settings" : "Fix";
    } else if (fw.ok) {
      chip.className = "fw-chip ok";
      chip.textContent = "Allowed";
      fixBtn.classList.add("hidden");
    } else if (fw.partial) {
      chip.className = "fw-chip warn";
      chip.textContent = "Port needs permission";
      fixBtn.classList.remove("hidden");
      fixBtn.textContent = "Fix";
    } else {
      chip.className = "fw-chip err";
      chip.textContent = "Blocked";
      fixBtn.classList.remove("hidden");
      fixBtn.textContent = "Fix";
    }
    $("netshCmds").textContent = (fw.commands || []).join("\n");
  }

  function buildMediaTile(item) {
    const tile = document.createElement("button");
    tile.type = "button";
    tile.className = "recent-tile";
    tile.onclick = () => api("/api/files/add", "POST", { paths: [item.path], autoplay: true });

    const wrap = document.createElement("div");
    wrap.className = "recent-thumb-wrap";
    const img = document.createElement("img");
    img.alt = "";
    img.src = item.thumb_key ? ("/api/thumb?key=" + encodeURIComponent(item.thumb_key)) : "";
    const dur = document.createElement("span");
    dur.className = "recent-dur mono";
    dur.textContent = fmtTime(item.duration);
    wrap.append(img, dur);

    const t = document.createElement("div");
    t.className = "recent-title";
    t.textContent = item.title;
    tile.append(wrap, t);
    return tile;
  }

  function renderEmptyRecent() {
    const rec = bootstrap.recent || [];
    $("emptyRecentSection").classList.toggle("hidden", rec.length === 0);
    const grid = $("emptyRecentGrid");
    grid.textContent = "";
    rec.slice(0, 8).forEach(item => grid.appendChild(buildMediaTile(item)));
  }

  function renderLibraryModal() {
    const roots = bootstrap.config.library_folders || [];
    const rootWrap = $("libraryRoots");
    rootWrap.textContent = "";
    roots.forEach(folder => {
      const chip = document.createElement("span");
      chip.className = "chip";
      const lbl = document.createElement("span");
      lbl.textContent = folder;
      const rm = document.createElement("button");
      rm.className = "chip-x";
      rm.type = "button";
      rm.setAttribute("aria-label", "Remove folder");
      setIconUi(rm, "x");
      rm.onclick = () => api("/api/library/remove_root", "POST", { folder });
      chip.append(lbl, rm);
      rootWrap.appendChild(chip);
    });

    const query = ($("txtLibSearch").value || "").trim().toLowerCase();
    const lib = (bootstrap.library || []).filter(item =>
      !query || String(item.title || "").toLowerCase().includes(query)
    );
    $("libraryEmpty").classList.toggle("hidden", lib.length > 0);
    const grid = $("libraryGrid");
    grid.textContent = "";
    lib.slice(0, 80).forEach(item => {
      const tile = buildMediaTile(item);
      tile.onclick = async () => {
        await api("/api/files/add", "POST", { paths: [item.path], autoplay: true });
        $("libraryModal").classList.add("hidden");
      };
      grid.appendChild(tile);
    });
  }

  function renderConfigForm() {
    const c = bootstrap.config;
    $("cfgWidth").value = c.max_width;
    $("cfgHeight").value = c.max_height;
    $("cfgFps").value = c.max_fps;
    $("cfgTargetBr").value = c.target_bitrate;
    $("cfgCapBr").value = c.bitrate_cap;
    $("cfgLateDrop").value = c.late_drop;
    $("cfgUseH264").checked = Boolean(c.use_h264);
    $("cfgUseGpu").checked = c.use_gpu !== false;
    updateGpuBadge(bootstrap.gpu);
    $("cfgPort").value = c.port;
    $("cfgBind").value = c.bind_address;
    $("cfgRemoteAdmin").checked = Boolean(c.allow_remote_admin);
    $("cfgMinimizeTray").checked = Boolean(c.minimize_to_tray);
    $("cfgNotifyJoin").checked = Boolean(c.notify_on_join);
    $("cfgAutostart").checked = Boolean(c.start_with_windows);
    $("cfgResetGuestsLeave").checked = Boolean(c.reset_when_guests_leave);

    const matchPreset = Object.entries(bootstrap.presets || {}).find(
      ([, p]) => p.max_width === c.max_width && p.max_fps === c.max_fps && p.target_bitrate === c.target_bitrate
    );
    const key = matchPreset ? matchPreset[0] : "custom";
    $("selPreset").value = key;
    document.querySelectorAll("#presetSeg button").forEach(b => {
      b.classList.toggle("active", b.dataset.preset === key);
    });
    $("customPresetNote").classList.toggle("hidden", key !== "custom");
  }

  function updateGpuBadge(gpu) {
    const el = $("gpuStatusBadge");
    if (!el || !gpu) return;
    if (!gpu.enabled) el.textContent = "Disabled (CPU)";
    else if (gpu.active) el.textContent = `${gpu.encoder_label} · ${gpu.decoder_label}`;
    else el.textContent = "No GPU encoder detected (CPU fallback)";
  }

  function renderTelemetry(stat) {
    $("stCpu").textContent = (stat.cpu_pct ?? 0).toFixed(1) + "%";
    $("stRam").textContent = Math.round(stat.ram_mb ?? 0) + " MB";
    $("stBitrate").textContent = Math.round(stat.bitrate_kbps ?? 0) + " kbps";
    $("stFps").textContent = String(stat.encode_fps ?? 0);
    $("stDropped").textContent = String(stat.frames_dropped ?? 0);
    $("stUptime").textContent = fmtTime(stat.uptime_sec ?? 0);
    if (stat.gpu) updateGpuBadge(stat.gpu);
    drawSparkline(bootstrap.stats_history || []);
  }

  function drawSparkline(history) {
    if ($("settingsDrawer").classList.contains("hidden")) return;
    const canvas = $("sparkline");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    if (history.length < 2) return;

    const maxBr = Math.max(500, ...history.map(x => x.bitrate_kbps || 0));
    const drawSeries = (vals, maxV, color) => {
      ctx.beginPath();
      vals.forEach((v, i) => {
        const x = (i / Math.max(1, history.length - 1)) * (w - 8) + 4;
        const y = h - 6 - ((v / maxV) * (h - 14));
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.stroke();
    };
    drawSeries(history.map(x => x.bitrate_kbps || 0), maxBr, "#6366f1");
    drawSeries(history.map(x => x.cpu_pct || 0), 100, "#22c55e");
  }

  function appendLogRow(entry) {
    const box = $("logList");
    const row = document.createElement("div");
    row.className = "log-row " + (entry.level || "info");
    const tsStr = entry.ts ? new Date(entry.ts * 1000).toLocaleTimeString() : "";
    row.textContent = `[${tsStr}] [${entry.category || "app"}] ${entry.message || ""}`;
    box.appendChild(row);
    while (box.children.length > 150) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  }

  function renderLogs() {
    $("logList").textContent = "";
    (bootstrap.logs || []).forEach(appendLogRow);
  }

  // ---------------- Remote Watch Stream Logic ----------------
  function renderRecentStreams() {
    const list = bootstrap?.config?.recent_streams || [];
    const wrap = $("recentStreamsWrap");
    const row = $("recentStreamsRow");
    row.textContent = "";
    wrap.classList.toggle("hidden", list.length === 0);
    list.forEach(entry => {
      const chip = document.createElement("span");
      chip.className = "chip";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-link";
      btn.textContent = entry.label || entry.url;
      btn.onclick = () => {
        $("txtRemoteUrl").value = entry.url;
        if (entry.nickname) $("txtRemoteNick").value = entry.nickname;
        connectRemoteStream();
      };
      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "chip-x";
      rm.setAttribute("aria-label", "Forget stream");
      setIconUi(rm, "x");
      rm.onclick = () => api("/api/remote_streams", "POST", { action: "remove", url: entry.url });
      chip.append(btn, rm);
      row.appendChild(chip);
    });
  }

  function applyWatchVolumeUi() {
    const v = $("watchVideo");
    v.volume = remoteVolPref;
    v.muted = remoteMutedPref;
    $("volWatch").value = String(remoteMutedPref ? 0 : remoteVolPref);
    setIconUi($("btnWatchMute"), (remoteMutedPref || remoteVolPref === 0) ? "volume-x" : "volume-2");
  }

  function remoteSend(obj) {
    if (remoteWs && remoteWs.readyState === 1) remoteWs.send(JSON.stringify(obj));
  }

  function remoteControl(obj) {
    if (!remoteCanControl || remoteInLobby) return false;
    remoteSend({ type: "control", ...obj });
    return true;
  }

  function remoteEstPos() {
    const now = Date.now();
    let p;
    if (remoteSeekTarget !== null && now - remoteSeekTargetAt < 800) {
      p = remoteSeekTarget + (remotePaused ? 0 : (now - remoteSeekTargetAt) / 1000);
    } else {
      p = remoteLastPos + (remotePaused ? 0 : (now - remoteLastPosAt) / 1000);
    }
    p = Math.max(0, p);
    return remoteDuration ? Math.min(p, remoteDuration) : p;
  }

  function remoteSeekTo(t) {
    const maxSeek = remoteDuration > 0
      ? Math.max(0, remoteDuration - Math.min(0.25, remoteDuration * 0.1))
      : Math.max(0, t);
    t = Math.min(Math.max(0, t), maxSeek);
    if (!remoteControl({ action: "seek", t })) {
      toast("info", "Only the host can seek right now.");
      return;
    }
    remoteSeekTarget = t;
    remoteSeekTargetAt = Date.now();
    $("watchSeek").value = String(t);
    $("watchCur").textContent = fmtTime(t);
  }

  function remoteRenderSub() {
    const el = $("watchSub");
    if (remoteSubEnabled && remoteCurrentSub && !remoteInLobby) {
      el.textContent = remoteCurrentSub;
      el.classList.remove("hidden");
    } else {
      el.textContent = "";
      el.classList.add("hidden");
    }
    $("btnWatchCc").classList.toggle("toggle-on", remoteSubEnabled);
  }

  function resetRemoteUi(overlayTitle, overlaySub, pillText) {
    $("watchOverlay").classList.remove("hidden");
    $("watchOverlayTitle").textContent = overlayTitle || "Not connected";
    $("watchOverlaySub").textContent = overlaySub || "Open File and select Join a stream to watch another host.";
    $("watchConnPill").textContent = pillText || "Disconnected";
    $("btnRemoteDisconnect").classList.add("hidden");
    $("watchSub").classList.add("hidden");
  }

  function disconnectRemote() {
    try { if (remotePc) remotePc.close(); } catch {}
    try { if (remoteWs) remoteWs.close(); } catch {}
    remotePc = null;
    remoteWs = null;
    remoteStream = null;
    remoteCanControl = false;
    remoteInLobby = true;
    remoteCurrentSub = "";
    $("watchVideo").srcObject = null;
    resetRemoteUi();
  }

  function connectRemoteStream() {
    const target = ($("txtRemoteUrl").value || "").trim();
    if (!target) {
      toast("warn", "Enter a stream link or IP:port first.");
      $("txtRemoteUrl").focus();
      return;
    }
    const nick = ($("txtRemoteNick").value || "Desktop").trim().slice(0, 32);
    if (nick) localStorage.setItem("wt_remote_nick", nick);
    const pin = ($("txtRemotePin").value || "").trim();

    $("watchModal").classList.add("hidden");
    setAppMode("remote");
    disconnectRemote();
    $("watchConnPill").textContent = "Connecting";
    $("watchOverlayTitle").textContent = "Connecting to stream";
    $("watchOverlaySub").textContent = target;
    $("btnRemoteDisconnect").classList.remove("hidden");

    const wsProto = location.protocol === "https:" ? "wss://" : "ws://";
    const qs = new URLSearchParams({ target, name: nick, pin });
    const ws = new WebSocket(`${wsProto}${location.host}/admin/remote-ws?${qs.toString()}`);
    remoteWs = ws;
    remoteStream = new MediaStream();
    const v = $("watchVideo");
    applyWatchVolumeUi();
    v.srcObject = remoteStream;

    const pc = new RTCPeerConnection();
    remotePc = pc;
    pc.addTransceiver("video", { direction: "recvonly" });
    pc.addTransceiver("audio", { direction: "recvonly" });

    pc.ontrack = ev => {
      if (!remoteStream.getTracks().some(t => t.id === ev.track.id)) {
        remoteStream.addTrack(ev.track);
      }
      playVideoGracefully(
        v,
        () => remoteMutedPref,
        () => {
          remoteMutedPref = true;
          applyWatchVolumeUi();
          toast("info", "Click the speaker icon to unmute stream audio.");
        }
      );
    };

    pc.onicecandidate = ev => {
      if (ev.candidate && remoteWs === ws && ws.readyState === 1) {
        remoteSend({ type: "ice", candidate: ev.candidate });
      }
    };

    let offerSent = false;
    ws.onmessage = async ev => {
      if (remoteWs !== ws) return;
      const m = JSON.parse(ev.data);
      if (m.type === "auth_required") {
        toast("warn", m.error || "Room PIN required.");
        $("watchModal").classList.remove("hidden");
        $("txtRemotePin").focus();
        resetRemoteUi("Room PIN required", "Enter the room PIN and select Join stream.", "PIN required");
        return;
      }
      if (m.type === "error") {
        toast("error", m.message || "Could not connect to stream.");
        resetRemoteUi("Connection error", m.message || "Could not connect to stream.", "Error");
        return;
      }
      if (m.type === "answer") {
        await pc.setRemoteDescription({ type: "answer", sdp: m.sdp });
      } else if (m.type === "state") {
        $("watchConnPill").textContent = "Connected";
        const isHost = Boolean(m.host);
        remoteCanControl = Boolean(m.can_control);
        remoteInLobby = (m.mode || "lobby") !== "playing";
        remotePaused = Boolean(m.paused);
        remoteDuration = m.duration || 0;
        remoteLastPos = m.pos || 0;
        remoteLastPosAt = Date.now();
        if (remoteSeekTarget !== null && Math.abs(remoteLastPos - remoteSeekTarget) < 1.2) {
          remoteSeekTarget = null;
        }

        const roleEl = $("watchRoleBadge");
        setIconUi(roleEl, isHost ? "crown" : "user");
        const roleTxt = document.createElement("span");
        roleTxt.textContent = isHost ? "HOST" : "VIEWER";
        roleEl.appendChild(roleTxt);
        $("watchOpenCtrlBadge").classList.toggle("hidden", isHost || !Boolean(m.everyone_control));
        setIconUi($("watchViewersBadge"), "users");
        const vcSpan = document.createElement("span");
        vcSpan.textContent = String(m.viewers || 1);
        $("watchViewersBadge").appendChild(vcSpan);

        const titleTxt = m.title || (remoteInLobby ? "Waiting for host to start" : "Live stream");
        $("watchTitle").textContent = titleTxt;
        $("tbWindowTitle").textContent = `${titleTxt} — VYROX`;

        const audioOnly = !remoteInLobby && !m.has_video;
        $("watchOverlay").classList.toggle("hidden", !remoteInLobby && !audioOnly);
        if (remoteInLobby) {
          $("watchOverlayTitle").textContent = "Waiting for host to open a video";
          $("watchOverlaySub").textContent = m.scheduled_at ? `Starts in ${fmtTime(Math.max(0, Math.round(m.scheduled_at - Date.now() / 1000)))}` : "";
        } else if (audioOnly) {
          $("watchOverlayTitle").textContent = m.title || "Audio stream";
          $("watchOverlaySub").textContent = "Audio-only stream";
        }

        $("watchSeek").max = remoteDuration || 100;
        setIconUi($("btnWatchPlayPause"), remotePaused ? "play" : "pause");
        $("watchDur").textContent = fmtTime(remoteDuration);
        $("btnWatchCc").classList.toggle("hidden", !Boolean(m.has_subtitles));
        remoteRenderSub();
        reconcileStageHudState();

        if (!offerSent) {
          offerSent = true;
          await sendRtcOffer(pc, ws);
        }
      } else if (m.type === "subtitle") {
        remoteCurrentSub = m.text || "";
        remoteRenderSub();
      } else if (m.type === "reaction" || m.type === "react") {
        spawnReaction($("watchReactionsLayer"), m.emoji || "");
      } else if (m.type === "kicked" || m.type === "banned") {
        toast("error", m.message || m.reason || "Removed from stream.");
        disconnectRemote();
        setAppMode("local");
      }
    };

    ws.onclose = () => {
      if (remoteWs === ws) {
        remoteWs = null;
        try { pc.close(); } catch {}
        remotePc = null;
        resetRemoteUi("Stream closed", "The host stopped streaming.", "Disconnected");
      }
    };
  }

  setInterval(() => {
    if (appMode === "remote" && remoteWs && remoteWs.readyState === 1 && !remoteInLobby) {
      const p = remoteEstPos();
      $("watchCur").textContent = fmtTime(p);
      if (!remoteDragging) $("watchSeek").value = String(p);
    }
  }, 250);

  // ---------------- Modals & Actions ----------------
  function openQrModal() {
    closePopovers();
    $("qrModal").classList.remove("hidden");
  }
  window.wtOpenQrModal = openQrModal;

  function openWatchModal() {
    closePopovers();
    $("watchModal").classList.remove("hidden");
    $("txtRemoteUrl").focus();
  }

  function openDownloadModal() {
    closePopovers();
    if (bootstrap?.download_dir) $("lblDlFolder").textContent = bootstrap.download_dir;
    $("downloadModal").classList.remove("hidden");
    $("txtDownloadUrl").focus();
  }

  function openLibraryModal() {
    closePopovers();
    $("libraryModal").classList.remove("hidden");
    $("txtLibSearch").focus();
  }

  function openRenameModal(cid, currentName) {
    renameTargetId = cid;
    renameTargetName = currentName;
    $("renameInput").value = currentName;
    $("renameModal").classList.remove("hidden");
    setTimeout(() => { $("renameInput").focus(); $("renameInput").select(); }, 20);
  }

  function openWelcomeModal() {
    const net = bootstrap.netinfo || {};
    $("welcomeUrl").textContent = net.share_url || "";
    $("welcomeQr").src = "/api/qr.svg?t=" + Date.now();
    const fw = bootstrap.firewall || {};
    $("welcomeFwText").textContent = fw.ok
      ? "Allowed on your local Wi-Fi network."
      : "Allow VYROX in Windows Firewall so viewers can connect.";
    $("btnWelcomeFixFw").classList.toggle("hidden", Boolean(fw.ok));
    $("welcomeModal").classList.remove("hidden");
  }

  async function openNativeFileOrPrompt() {
    closePopovers();
    if (appMode !== "local") await setAppMode("local");
    try {
      const res = await api("/api/dialog/open", "POST", {});
      if (res.errors && res.errors.length) {
        res.errors.forEach(e => toast("error", `${e.path}: ${e.error}`));
      }
    } catch (err) {
      toast("error", err.message);
    }
  }

  async function scanFolderAction() {
    closePopovers();
    try {
      const res = await api("/api/dialog/folder", "POST", {});
      if (!res.cancelled) {
        if (appMode !== "local") await setAppMode("local");
        toast("success", `Indexed ${res.count || 0} media files.`);
        openLibraryModal();
      }
    } catch (err) {
      toast("error", err.message);
    }
  }

  // Titlebar File Menu Actions
  $("menuOpenFile").onclick = openNativeFileOrPrompt;
  $("menuAddFolder").onclick = scanFolderAction;
  $("menuAddFromLink").onclick = openDownloadModal;
  $("menuJoinStream").onclick = openWatchModal;
  $("menuLibrary").onclick = openLibraryModal;
  $("menuPlayPause").onclick = () => { closePopovers(); $("btnPlayPause").click(); };
  $("menuEndStream").onclick = () => { closePopovers(); $("btnStopStream").click(); };
  $("menuCopyInvite").onclick = () => { closePopovers(); $("btnCopyUrl").click(); };
  $("menuFullscreenQr").onclick = openQrModal;
  $("menuDataFolder").onclick = () => { closePopovers(); api("/api/system/action", "POST", { action: "open_data" }); };
  $("menuLogsFolder").onclick = () => { closePopovers(); api("/api/system/action", "POST", { action: "open_logs" }); };
  $("menuQuit").onclick = () => {
    closePopovers();
    const bridge = pyBridge();
    if (bridge && bridge.quit_app) bridge.quit_app();
    else toast("info", "Use system tray Quit in the desktop app.");
  };

  // Empty State & Quick Header Actions
  $("btnHeaderJoin").onclick = openWatchModal;
  $("btnHeaderDownload").onclick = openDownloadModal;
  $("btnHeroOpen").onclick = openNativeFileOrPrompt;
  $("btnHeroFolder").onclick = scanFolderAction;
  $("btnHeroLink").onclick = openDownloadModal;
  $("btnHeroJoin").onclick = openWatchModal;
  $("btnOpenLibFromEmpty").onclick = openLibraryModal;
  $("btnAddFolderLib").onclick = scanFolderAction;

  // Header Invite Popover
  $("btnInvite").onclick = e => {
    e.stopPropagation();
    const pop = $("invitePopover");
    const open = pop.classList.contains("hidden");
    closePopovers(open ? "invite" : null);
    pop.classList.toggle("hidden", !open);
    $("btnInvite").setAttribute("aria-expanded", String(open));
  };
  $("btnCloseInvite").onclick = () => closePopovers();
  $("btnFullscreenQr").onclick = openQrModal;
  $("btnCloseQrModal").onclick = () => $("qrModal").classList.add("hidden");
  $("qrModal").onclick = e => { if (e.target === $("qrModal")) $("qrModal").classList.add("hidden"); };

  $("btnTogglePinEye").onclick = () => {
    const inp = $("txtPinCode");
    const masked = inp.type === "password";
    inp.type = masked ? "text" : "password";
    setIconUi($("btnTogglePinEye"), masked ? "eye-off" : "eye");
  };

  $("btnCopyUrl").onclick = async () => {
    const url = $("shareUrlInput").value;
    try { await navigator.clipboard.writeText(url); } catch {
      $("shareUrlInput").select();
      try { document.execCommand("copy"); } catch {}
    }
    toast("success", "Invite link copied.");
  };

  $("btnShareLink").onclick = async () => {
    const url = $("shareUrlInput").value;
    if (navigator.share) {
      try {
        await navigator.share({ title: "Join my VYROX stream", url });
        return;
      } catch {}
    }
    try { await navigator.clipboard.writeText(url); } catch {}
    toast("info", "Invite link copied to share with viewers.");
  };

  $("btnSaveSvg").onclick = async () => {
    const res = await api("/api/qr/save", "POST", { format: "svg" });
    if (res.saved) toast("success", "Saved QR SVG.");
  };
  $("btnSavePng").onclick = async () => {
    const res = await api("/api/qr/save", "POST", { format: "png" });
    if (res.saved) toast("success", "Saved QR PNG.");
  };

  $("selAdapter").onchange = () => api("/api/netinfo", "PUT", { selected_ip: $("selAdapter").value });
  $("btnSaveNetHost").onclick = () => api("/api/netinfo", "PUT", { manual_host: $("txtManualHost").value });
  $("chkPinEnabled").onchange = () => api("/api/room", "POST", { pin_enabled: $("chkPinEnabled").checked });
  $("chkIncludePin").onchange = () => api("/api/room", "POST", { include_pin_in_link: $("chkIncludePin").checked });
  $("btnSavePin").onclick = async () => {
    await api("/api/room", "POST", { pin_code: $("txtPinCode").value });
    toast("success", "Room PIN updated.");
  };
  $("btnFixFirewall").onclick = async () => {
    try {
      const res = await api("/api/firewall/fix", "POST", {});
      toast("success", res.message);
    } catch (err) {
      toast("error", err.message);
    }
  };

  // Tracks Popover
  $("btnTracksPopover").onclick = e => {
    e.stopPropagation();
    if (!bootstrap?.playback || bootstrap.playback.mode !== "playing") {
      toast("info", "Start playing media to switch audio or subtitle tracks.");
      return;
    }
    const pop = $("tracksPopover");
    const open = pop.classList.contains("hidden");
    closePopovers(open ? "tracks" : null);
    pop.classList.toggle("hidden", !open);
    $("btnTracksPopover").setAttribute("aria-expanded", String(open));
    keepStageHudAlive();
  };
  $("btnCloseTracks").onclick = () => {
    closePopovers();
    keepStageHudAlive();
  };

  // Local Transport & Volume (no disabled buttons — guide with toasts)
  function requirePlayingLocal() {
    if (bootstrap?.playback?.mode === "playing") return true;
    toast("info", "Open a video or pick a file to play.");
    return false;
  }

  $("btnPlayPause").onclick = async () => {
    if (bootstrap?.playback?.mode === "playing") {
      await api("/api/control", "POST", { action: "toggle" });
    } else if (bootstrap?.playlist?.items?.length) {
      await api("/api/playlist/play", "POST", { id: bootstrap.playlist.items[0].id });
    } else {
      toast("info", "Open a video or pick a file to play.");
    }
  };
  $("btnPrev").onclick = () => {
    if (!bootstrap?.playlist?.items?.length) {
      toast("info", "Queue is empty.");
      return;
    }
    api("/api/control", "POST", { action: "prev" });
  };
  $("btnNext").onclick = () => {
    if (!bootstrap?.playlist?.items?.length) {
      toast("info", "Queue is empty.");
      return;
    }
    api("/api/control", "POST", { action: "next" });
  };
  $("btnBack10").onclick = () => {
    if (requirePlayingLocal()) api("/api/control", "POST", { action: "seek", t: Math.max(0, (bootstrap.playback.pos || 0) - 10) });
  };
  $("btnFwd10").onclick = () => {
    if (requirePlayingLocal()) api("/api/control", "POST", { action: "seek", t: (bootstrap.playback.pos || 0) + 10 });
  };
  $("btnStopStream").onclick = () => {
    if (bootstrap?.playback?.mode === "playing") api("/api/control", "POST", { action: "stop" });
    else toast("info", "No active stream to end.");
  };
  $("btnLeaveRemote").onclick = () => {
    disconnectRemote();
    setAppMode("local");
  };

  $("btnPreviewMute").onclick = () => {
    previewMutedPref = !previewMutedPref;
    if (!previewMutedPref && previewVolPref === 0) previewVolPref = 1;
    localStorage.setItem("wt_local_muted", String(previewMutedPref));
    localStorage.setItem("wt_local_vol", String(previewVolPref));
    applyLocalVolumeUi();
  };
  $("volLocal").oninput = () => {
    const val = parseFloat($("volLocal").value);
    previewVolPref = val;
    previewMutedPref = val === 0;
    localStorage.setItem("wt_local_vol", String(val));
    localStorage.setItem("wt_local_muted", String(previewMutedPref));
    applyLocalVolumeUi();
  };

  $("btnLocalPip").onclick = async () => {
    if (!requirePlayingLocal()) return;
    const v = $("previewVideo");
    try {
      if (document.pictureInPictureElement) await document.exitPictureInPicture();
      else if (v.requestPictureInPicture) await v.requestPictureInPicture();
      else toast("info", "Picture in picture is not available here.");
    } catch {
      toast("info", "Picture in picture could not start.");
    }
  };
  $("btnLocalFs").onclick = () => setFullscreen(!isFullscreen);
  $("btnExitLocalFs").onclick = () => setFullscreen(false);

  function bindVideoClickAndDblClick(videoEl, onSingle, onDbl) {
    let clickT = null;
    videoEl.addEventListener("click", () => {
      if (clickT) clearTimeout(clickT);
      clickT = setTimeout(() => { clickT = null; onSingle(); }, 200);
    });
    videoEl.addEventListener("dblclick", () => {
      if (clickT) { clearTimeout(clickT); clickT = null; }
      onDbl();
    });
  }
  bindVideoClickAndDblClick(
    $("previewVideo"),
    () => { if (bootstrap?.playback?.mode === "playing") api("/api/control", "POST", { action: "toggle" }); },
    () => setFullscreen(!isFullscreen)
  );

  $("seekBar").oninput = () => { draggingSeek = true; $("lblCur").textContent = fmtTime($("seekBar").value); };
  $("seekBar").onchange = async () => {
    draggingSeek = false;
    if (requirePlayingLocal()) await api("/api/control", "POST", { action: "seek", t: parseFloat($("seekBar").value) });
  };
  $("selAudio").onchange = () => {
    const idx = parseInt($("selAudio").value, 10);
    if (!Number.isNaN(idx)) api("/api/tracks/audio", "POST", { index: idx });
  };
  $("selSubtitle").onchange = () => api("/api/tracks/subtitle", "POST", JSON.parse($("selSubtitle").value));

  // Up Next Loop / Shuffle / Clear
  $("btnLoop").onclick = async () => {
    const order = ["off", "all", "one"];
    const cur = bootstrap?.playlist?.loop_mode || "off";
    const next = order[(order.indexOf(cur) + 1) % order.length];
    await api("/api/playlist/mode", "POST", { loop_mode: next });
  };
  $("btnShuffle").onclick = async () => {
    await api("/api/playlist/mode", "POST", { shuffle: !bootstrap?.playlist?.shuffle });
  };
  $("btnClearPlaylist").onclick = () => {
    if (!bootstrap?.playlist?.items?.length) {
      toast("info", "Queue is already empty.");
      return;
    }
    api("/api/playlist/clear", "POST", {});
  };

  // Remote Transport & Volume
  $("watchConnectForm").addEventListener("submit", e => {
    e.preventDefault();
    connectRemoteStream();
  });
  $("btnCloseWatchModal").onclick = () => $("watchModal").classList.add("hidden");
  $("watchModal").onclick = e => { if (e.target === $("watchModal")) $("watchModal").classList.add("hidden"); };
  $("btnRemoteDisconnect").onclick = () => {
    disconnectRemote();
    $("watchModal").classList.add("hidden");
    setAppMode("local");
  };

  $("btnWatchPlayPause").onclick = () => {
    if (!remoteCanControl || remoteInLobby) {
      toast("info", "Only the host can control playback.");
      return;
    }
    remoteControl({ action: remotePaused ? "play" : "pause" });
  };
  $("btnWatchBack10").onclick = () => remoteSeekTo(remoteEstPos() - 10);
  $("btnWatchFwd10").onclick = () => remoteSeekTo(remoteEstPos() + 10);
  $("watchSeek").oninput = () => { remoteDragging = true; $("watchCur").textContent = fmtTime($("watchSeek").value); };
  $("watchSeek").onchange = () => { remoteDragging = false; remoteSeekTo(parseFloat($("watchSeek").value)); };
  $("btnWatchMute").onclick = () => {
    remoteMutedPref = !remoteMutedPref;
    if (!remoteMutedPref && remoteVolPref === 0) remoteVolPref = 1;
    localStorage.setItem("wt_watch_muted", String(remoteMutedPref));
    localStorage.setItem("wt_watch_vol", String(remoteVolPref));
    applyWatchVolumeUi();
  };
  $("volWatch").oninput = () => {
    const val = parseFloat($("volWatch").value);
    remoteVolPref = val;
    remoteMutedPref = val === 0;
    localStorage.setItem("wt_watch_vol", String(val));
    localStorage.setItem("wt_watch_muted", String(remoteMutedPref));
    applyWatchVolumeUi();
  };
  $("btnWatchCc").onclick = () => { remoteSubEnabled = !remoteSubEnabled; remoteRenderSub(); };
  $("btnWatchPip").onclick = async () => {
    const v = $("watchVideo");
    try {
      if (document.pictureInPictureElement) await document.exitPictureInPicture();
      else if (v.requestPictureInPicture) await v.requestPictureInPicture();
    } catch {}
  };
  $("btnWatchFs").onclick = () => setFullscreen(!isFullscreen);
  $("btnExitWatchFs").onclick = () => setFullscreen(false);
  bindVideoClickAndDblClick(
    $("watchVideo"),
    () => { if (remoteCanControl && !remoteInLobby) remoteControl({ action: remotePaused ? "play" : "pause" }); },
    () => setFullscreen(!isFullscreen)
  );

  // Room & Viewers Actions
  $("btnBecomeHost").onclick = () => api("/api/host", "POST", { take: true });
  $("btnBecomeHost2").onclick = () => {
    if (bootstrap?.room?.admin_is_host) { toast("info", "You are already the host."); return; }
    api("/api/host", "POST", { take: true });
  };
  $("btnDrawerBecomeHost").onclick = () => {
    if (bootstrap?.room?.admin_is_host) { toast("info", "You are already the host."); return; }
    api("/api/host", "POST", { take: true });
  };
  $("btnReleaseHost").onclick = () => {
    if (!bootstrap?.room?.admin_is_host) { toast("info", "Host control is already shared."); return; }
    api("/api/host", "POST", { release: true });
  };
  $("btnKickAll").onclick = () => {
    if (!bootstrap?.room?.viewer_count) { toast("info", "No viewers to remove."); return; }
    api("/api/room", "POST", { kick_all: true });
  };

  document.querySelectorAll("#hostPolicySeg button").forEach(btn => {
    btn.onclick = () => api("/api/host", "POST", { policy: btn.dataset.policy });
  });
  $("chkEveryoneControl").onchange = () => api("/api/room", "POST", { let_everyone_control: $("chkEveryoneControl").checked });
  $("chkPauseOnHostDc").onchange = () => api("/api/room", "POST", { pause_on_host_disconnect: $("chkPauseOnHostDc").checked });
  $("chkRoomLock").onchange = () => api("/api/room", "POST", { locked: $("chkRoomLock").checked });
  $("chkChatEnabled").onchange = () => api("/api/room", "POST", { chat_enabled: $("chkChatEnabled").checked });
  $("btnQuickEnableChat").onclick = () => api("/api/room", "POST", { chat_enabled: true });
  $("numMaxViewers").onchange = () => api("/api/room", "POST", { max_viewers: parseInt($("numMaxViewers").value || "12", 10) });

  $("btnClearAdminChat").onclick = () => api("/api/chat", "POST", { action: "clear" });
  $("adminChatForm").addEventListener("submit", async e => {
    e.preventDefault();
    const inp = $("adminChatInput");
    const text = (inp.value || "").trim();
    if (!text) return;
    const name = ($("txtAdminChatName").value || "Host").trim() || "Host";
    localStorage.setItem("wt_admin_chat_name", name);
    try {
      await api("/api/chat", "POST", { action: "chat", name, text });
      inp.value = "";
    } catch (err) {
      toast("error", err.message);
    }
  });
  document.querySelectorAll(".admin-react-btn").forEach(btn => {
    btn.onclick = () => {
      const name = ($("txtAdminChatName").value || "Host").trim() || "Host";
      api("/api/chat", "POST", { action: "reaction", name, emoji: btn.dataset.emoji }).catch(() => {});
    };
  });

  // Rename, Library, Welcome Modals
  $("btnCancelRename").onclick = () => $("renameModal").classList.add("hidden");
  $("renameModal").onclick = e => { if (e.target === $("renameModal")) $("renameModal").classList.add("hidden"); };
  $("renameForm").addEventListener("submit", async e => {
    e.preventDefault();
    const clean = ($("renameInput").value || "").trim().slice(0, 32);
    $("renameModal").classList.add("hidden");
    if (clean && renameTargetId && clean !== renameTargetName) {
      await api(`/api/clients/${renameTargetId}/rename`, "POST", { name: clean });
      toast("success", `Renamed to ${clean}.`);
    }
  });

  $("btnCloseLibraryModal").onclick = () => $("libraryModal").classList.add("hidden");
  $("libraryModal").onclick = e => { if (e.target === $("libraryModal")) $("libraryModal").classList.add("hidden"); };
  $("txtLibSearch").oninput = renderLibraryModal;

  $("btnWelcomeFixFw").onclick = async () => {
    try {
      const res = await api("/api/firewall/fix", "POST", {});
      toast("success", res.message);
      openWelcomeModal();
    } catch (err) {
      toast("error", err.message);
    }
  };
  $("btnWelcomeDone").onclick = async () => {
    $("welcomeModal").classList.add("hidden");
    await api("/api/system/action", "POST", { action: "dismiss_welcome" });
  };

  // Settings Drawer Preset & Save
  document.querySelectorAll("#presetSeg button").forEach(btn => {
    btn.onclick = () => {
      const key = btn.dataset.preset;
      const p = bootstrap?.presets?.[key];
      if (!p) return;
      $("selPreset").value = key;
      $("cfgWidth").value = p.max_width;
      $("cfgHeight").value = p.max_height;
      $("cfgFps").value = p.max_fps;
      $("cfgTargetBr").value = p.target_bitrate;
      $("cfgCapBr").value = p.bitrate_cap;
      document.querySelectorAll("#presetSeg button").forEach(b => b.classList.toggle("active", b === btn));
      $("customPresetNote").classList.add("hidden");
    };
  });

  $("btnSetSchedule").onclick = () => {
    const val = $("dtSchedule").value;
    if (!val) { toast("info", "Pick a date and time first."); return; }
    const ts = Math.floor(new Date(val).getTime() / 1000);
    api("/api/room", "POST", { scheduled_at: ts });
    toast("success", "Start timer set.");
  };
  $("btnClearSchedule").onclick = () => {
    $("dtSchedule").value = "";
    api("/api/room", "POST", { scheduled_at: null });
  };

  $("btnSaveConfig").onclick = async () => {
    try {
      await api("/api/config", "PUT", {
        preset: $("selPreset").value,
        max_width: parseInt($("cfgWidth").value, 10),
        max_height: parseInt($("cfgHeight").value, 10),
        max_fps: parseInt($("cfgFps").value, 10),
        target_bitrate: parseInt($("cfgTargetBr").value, 10),
        bitrate_cap: parseInt($("cfgCapBr").value, 10),
        late_drop: parseFloat($("cfgLateDrop").value),
        use_h264: $("cfgUseH264").checked,
        use_gpu: $("cfgUseGpu").checked,
        port: parseInt($("cfgPort").value, 10),
        bind_address: $("cfgBind").value,
        allow_remote_admin: $("cfgRemoteAdmin").checked,
        minimize_to_tray: $("cfgMinimizeTray").checked,
        notify_on_join: $("cfgNotifyJoin").checked,
        start_with_windows: $("cfgAutostart").checked,
        reset_when_guests_leave: $("cfgResetGuestsLeave").checked,
        rebind_now: true,
      });
      toast("success", "Settings saved.");
      closeSettingsDrawer();
    } catch (err) {
      toast("error", err.message);
    }
  };

  $("btnOpenData").onclick = () => api("/api/system/action", "POST", { action: "open_data" });
  $("btnOpenLogs").onclick = () => api("/api/system/action", "POST", { action: "open_logs" });
  $("btnUseSuggestedPort").onclick = async () => {
    if (!bootstrap?.suggested_port) return;
    await api("/api/config", "PUT", { port: bootstrap.suggested_port, rebind_now: true });
    toast("success", "Switched viewer port to " + bootstrap.suggested_port + ".");
  };
  $("btnResumeLast").onclick = () => api("/api/control", "POST", { action: "resume_last" });
  $("btnDismissResume").onclick = () => $("resumeBanner").classList.add("hidden");

  // ---------------- Command Palette (Ctrl+K) ----------------
  const COMMANDS = [
    { id: "open", label: "Open file", icon: "file-video", kbd: "", run: () => openNativeFileOrPrompt() },
    { id: "folder", label: "Add folder", icon: "folder-plus", kbd: "", run: () => scanFolderAction() },
    { id: "link", label: "Add from link", icon: "link", kbd: "", run: () => openDownloadModal() },
    { id: "join", label: "Join a stream", icon: "radio", kbd: "", run: () => openWatchModal() },
    { id: "library", label: "Browse library", icon: "library", kbd: "", run: () => openLibraryModal() },
    { id: "invite", label: "Invite viewers", icon: "user-plus", kbd: "", run: () => $("btnInvite").click() },
    { id: "copy", label: "Copy invite link", icon: "copy", kbd: "", run: () => $("btnCopyUrl").click() },
    { id: "qr", label: "Show fullscreen QR", icon: "qr-code", kbd: "", run: () => openQrModal() },
    { id: "play", label: "Play or pause", icon: "play", kbd: "Space", run: () => $("btnPlayPause").click() },
    { id: "host", label: "Make me host", icon: "crown", kbd: "", run: () => $("btnBecomeHost2").click() },
    { id: "end", label: "End stream", icon: "square", kbd: "", run: () => $("btnStopStream").click() },
    { id: "mute", label: "Toggle mute", icon: "volume-2", kbd: "M", run: () => $("btnPreviewMute").click() },
    { id: "fs", label: "Toggle fullscreen", icon: "maximize", kbd: "F", run: () => setFullscreen(!isFullscreen) },
    { id: "settings", label: "Open settings", icon: "settings", kbd: "", run: () => openSettingsDrawer() },
  ];

  let cmdSelectedIdx = 0;
  let cmdFiltered = COMMANDS.slice();

  function renderCmdList() {
    const q = ($("cmdInput").value || "").trim().toLowerCase();
    cmdFiltered = COMMANDS.filter(c => !q || c.label.toLowerCase().includes(q));
    if (cmdSelectedIdx >= cmdFiltered.length) cmdSelectedIdx = 0;
    const list = $("cmdList");
    list.textContent = "";
    cmdFiltered.forEach((cmd, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cmd-item" + (idx === cmdSelectedIdx ? " selected" : "");
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", String(idx === cmdSelectedIdx));

      const left = document.createElement("span");
      left.className = "cmd-item-left";
      setIconUi(left, cmd.icon, cmd.label);

      const kbd = document.createElement("span");
      kbd.className = "cmd-kbd mono";
      kbd.textContent = cmd.kbd;

      btn.append(left, kbd);
      btn.onclick = () => {
        $("cmdModal").classList.add("hidden");
        cmd.run();
      };
      list.appendChild(btn);
    });
  }

  function openCmdPalette() {
    closePopovers();
    $("cmdInput").value = "";
    cmdSelectedIdx = 0;
    renderCmdList();
    $("cmdModal").classList.remove("hidden");
    setTimeout(() => $("cmdInput").focus(), 20);
  }

  $("btnCmdPalette").onclick = openCmdPalette;
  $("cmdModal").onclick = e => { if (e.target === $("cmdModal")) $("cmdModal").classList.add("hidden"); };
  $("cmdInput").oninput = () => { cmdSelectedIdx = 0; renderCmdList(); };
  $("cmdInput").addEventListener("keydown", e => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (cmdFiltered.length) cmdSelectedIdx = (cmdSelectedIdx + 1) % cmdFiltered.length;
      renderCmdList();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (cmdFiltered.length) cmdSelectedIdx = (cmdSelectedIdx - 1 + cmdFiltered.length) % cmdFiltered.length;
      renderCmdList();
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (cmdFiltered[cmdSelectedIdx]) {
        $("cmdModal").classList.add("hidden");
        cmdFiltered[cmdSelectedIdx].run();
      }
    }
  });

  // ---------------- Global Keyboard Shortcuts ----------------
  document.addEventListener("keydown", e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if ($("cmdModal").classList.contains("hidden")) openCmdPalette();
      else $("cmdModal").classList.add("hidden");
      return;
    }
    if (e.key === "Escape") {
      closePopovers();
      if (!$("cmdModal").classList.contains("hidden")) { $("cmdModal").classList.add("hidden"); return; }
      if (!$("settingsDrawer").classList.contains("hidden")) { closeSettingsDrawer(); return; }
      if (!$("downloadModal").classList.contains("hidden")) { $("downloadModal").classList.add("hidden"); return; }
      if (!$("watchModal").classList.contains("hidden")) { $("watchModal").classList.add("hidden"); return; }
      if (!$("libraryModal").classList.contains("hidden")) { $("libraryModal").classList.add("hidden"); return; }
      if (!$("renameModal").classList.contains("hidden")) { $("renameModal").classList.add("hidden"); return; }
      if (!$("qrModal").classList.contains("hidden")) { $("qrModal").classList.add("hidden"); return; }
      if (!$("welcomeModal").classList.contains("hidden")) { $("welcomeModal").classList.add("hidden"); return; }
      if (isFullscreen) { setFullscreen(false); return; }
      return;
    }

    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const tag = e.target && e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

    const k = e.key;
    if (appMode === "local") {
      if (!bootstrap?.playback || bootstrap.playback.mode !== "playing") return;
      if (k === " " || k === "k" || k === "K") { e.preventDefault(); api("/api/control", "POST", { action: "toggle" }); }
      else if (k === "f" || k === "F") { e.preventDefault(); setFullscreen(!isFullscreen); }
      else if (k === "m" || k === "M") { e.preventDefault(); $("btnPreviewMute").click(); }
      else if (k === "ArrowLeft") { e.preventDefault(); api("/api/control", "POST", { action: "seek", t: Math.max(0, (bootstrap.playback.pos || 0) - 5) }); }
      else if (k === "ArrowRight") { e.preventDefault(); api("/api/control", "POST", { action: "seek", t: (bootstrap.playback.pos || 0) + 5 }); }
      else if (k === "j" || k === "J") { e.preventDefault(); $("btnBack10").click(); }
      else if (k === "l" || k === "L") { e.preventDefault(); $("btnFwd10").click(); }
      else if (k.length === 1 && k >= "0" && k <= "9") {
        e.preventDefault();
        api("/api/control", "POST", { action: "seek", t: (bootstrap.playback.duration || 0) * Number(k) / 10 });
      }
      keepStageHudAlive();
    } else if (appMode === "remote" && remoteWs) {
      if (k === " " || k === "k" || k === "K") { e.preventDefault(); $("btnWatchPlayPause").click(); }
      else if (k === "f" || k === "F") { e.preventDefault(); setFullscreen(!isFullscreen); }
      else if (k === "m" || k === "M") { e.preventDefault(); $("btnWatchMute").click(); }
      else if (k === "c" || k === "C") { e.preventDefault(); $("btnWatchCc").click(); }
      else if (k === "ArrowLeft") { e.preventDefault(); remoteSeekTo(remoteEstPos() - 5); }
      else if (k === "ArrowRight") { e.preventDefault(); remoteSeekTo(remoteEstPos() + 5); }
      keepStageHudAlive();
    }
  });

  // Drag & Drop Overlay
  let dragDepth = 0;
  window.addEventListener("dragenter", e => {
    if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
      dragDepth++;
      $("dropOverlay").classList.remove("hidden");
    }
  });
  window.addEventListener("dragover", e => {
    e.preventDefault();
  });
  window.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) $("dropOverlay").classList.add("hidden");
  });
  window.addEventListener("drop", () => {
    dragDepth = 0;
    $("dropOverlay").classList.add("hidden");
    if (appMode !== "local") setAppMode("local");
    if (!bootstrap?.desktop_mode) {
      toast("info", "Drag and drop works in the desktop window. Use Open file or Add folder here.");
    }
  });

  // ---------------- URL Downloader ----------------
  let dlProbeData = null;
  let dlMode = "video";
  const dlJobs = [];

  function upsertDownloadJob(job) {
    const idx = dlJobs.findIndex(j => j.id === job.id);
    if (idx >= 0) dlJobs[idx] = job;
    else dlJobs.unshift(job);
    if (dlJobs.length > 15) dlJobs.length = 15;
  }

  function populateDownloadQualities() {
    const sel = $("selDlQuality");
    sel.textContent = "";
    if (!dlProbeData) return;
    const list = dlMode === "audio" ? (dlProbeData.audio_qualities || []) : (dlProbeData.video_qualities || []);
    list.forEach(q => {
      const opt = document.createElement("option");
      opt.value = q.id;
      opt.textContent = q.size_text ? `${q.label} — ${q.size_text}` : q.label;
      sel.appendChild(opt);
    });
  }

  function renderDownloadJobs() {
    const wrap = $("downloadJobsWrap");
    const list = $("downloadJobsList");
    wrap.classList.toggle("hidden", dlJobs.length === 0);
    list.textContent = "";

    dlJobs.forEach(job => {
      const card = document.createElement("div");
      card.className = "dl-job";

      const top = document.createElement("div");
      top.className = "dl-job-top";
      const title = document.createElement("div");
      title.className = "dl-job-title";
      title.textContent = job.title || job.url;

      const acts = document.createElement("div");
      acts.className = "btn-row";
      if (job.status === "queued" || job.status === "downloading" || job.status === "processing") {
        const bCancel = document.createElement("button");
        bCancel.className = "btn secondary compact danger-txt";
        bCancel.type = "button";
        bCancel.textContent = "Cancel";
        bCancel.onclick = () => api(`/api/downloads/${job.id}/cancel`, "POST", {}).catch(() => {});
        acts.appendChild(bCancel);
      } else if (job.status === "done" && job.output_path) {
        const bPlay = document.createElement("button");
        bPlay.className = "btn secondary compact";
        bPlay.type = "button";
        bPlay.textContent = "Play";
        bPlay.onclick = async () => {
          await api("/api/files/add", "POST", { paths: [job.output_path], autoplay: true });
          $("downloadModal").classList.add("hidden");
        };
        const bQueue = document.createElement("button");
        bQueue.className = "btn ghost compact";
        bQueue.type = "button";
        bQueue.textContent = "Queue";
        bQueue.onclick = () => api("/api/files/add", "POST", { paths: [job.output_path], autoplay: false });
        acts.append(bPlay, bQueue);
      }
      top.append(title, acts);

      const bar = document.createElement("div");
      bar.className = "dl-bar";
      const fill = document.createElement("div");
      fill.className = "dl-bar-fill";
      fill.style.width = `${Math.max(0, Math.min(100, job.percent || 0))}%`;
      bar.appendChild(fill);

      const meta = document.createElement("div");
      meta.className = "dl-job-meta";
      let statusTxt = job.status;
      if (job.status === "downloading") {
        statusTxt = `Downloading ${(job.percent || 0).toFixed(1)}%`;
      } else if (job.status === "processing") {
        statusTxt = "Processing media";
      } else if (job.status === "done") {
        statusTxt = "Ready in library";
      } else if (job.status === "error") {
        statusTxt = `Failed: ${job.error || "Unknown error"}`;
      }
      const left = document.createElement("span");
      left.textContent = statusTxt;
      const right = document.createElement("span");
      right.textContent = job.mode === "audio" ? "Audio" : "Video";
      meta.append(left, right);

      card.append(top, bar, meta);
      list.appendChild(card);
    });
  }

  $("btnCloseDownloadModal").onclick = () => $("downloadModal").classList.add("hidden");
  $("downloadModal").onclick = e => { if (e.target === $("downloadModal")) $("downloadModal").classList.add("hidden"); };

  document.querySelectorAll("#dlModeSeg button").forEach(btn => {
    btn.onclick = () => {
      dlMode = btn.dataset.dlMode === "audio" ? "audio" : "video";
      document.querySelectorAll("#dlModeSeg button").forEach(b => b.classList.toggle("active", b === btn));
      populateDownloadQualities();
    };
  });

  let dlProbing = false;
  $("downloadProbeForm").addEventListener("submit", async e => {
    e.preventDefault();
    if (dlProbing) { toast("info", "Already fetching media details."); return; }
    const url = ($("txtDownloadUrl").value || "").trim();
    if (!url) { toast("info", "Paste a link first to fetch formats."); $("txtDownloadUrl").focus(); return; }
    dlProbing = true;
    $("btnProbeDownload").textContent = "Fetching...";
    try {
      dlProbeData = await api("/api/downloads/probe", "POST", { url });
      $("dlTitle").textContent = dlProbeData.title || "Media";
      $("dlMeta").textContent = [
        dlProbeData.extractor,
        dlProbeData.uploader,
        dlProbeData.duration ? fmtTime(dlProbeData.duration) : "",
      ].filter(Boolean).join(" · ");
      const th = $("dlThumb");
      if (dlProbeData.thumbnail) {
        th.src = dlProbeData.thumbnail;
        th.classList.remove("hidden");
      } else {
        th.classList.add("hidden");
      }
      populateDownloadQualities();
      $("downloadOptionsBox").classList.remove("hidden");
    } catch (err) {
      toast("error", err.message);
    } finally {
      dlProbing = false;
      $("btnProbeDownload").textContent = "Fetch media";
    }
  });

  $("btnPickDlFolder").onclick = async () => {
    try {
      const res = await api("/api/downloads/folder", "POST", {});
      if (!res.cancelled && res.download_dir) {
        bootstrap.download_dir = res.download_dir;
        $("lblDlFolder").textContent = res.download_dir;
      }
    } catch (err) {
      toast("error", err.message);
    }
  };

  $("btnStartDownload").onclick = async () => {
    if (!dlProbeData) {
      toast("info", "Fetch a link first before downloading.");
      return;
    }
    try {
      const res = await api("/api/downloads/start", "POST", {
        url: dlProbeData.url,
        mode: dlMode,
        quality: $("selDlQuality").value,
        title: dlProbeData.title || "",
      });
      if (res.job) {
        upsertDownloadJob(res.job);
        renderDownloadJobs();
      }
    } catch (err) {
      toast("error", err.message);
    }
  };

  // Pre-fill saved nicknames
  $("txtRemoteNick").value = localStorage.getItem("wt_remote_nick") || "Desktop";
  $("txtAdminChatName").value = localStorage.getItem("wt_admin_chat_name") || "Host";

  // Boot
  (async () => {
    try {
      bootstrap = await api("/api/bootstrap");
      CSRF_TOKEN = bootstrap.csrf_token || "";
      renderAll();
      openAdminWs();
      connectPreview();
    } catch (err) {
      toast("error", "Failed to initialize VYROX: " + err.message);
    }
  })();
})();
