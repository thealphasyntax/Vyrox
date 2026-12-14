import asyncio
import json
import threading
import time
import traceback
from fractions import Fraction

import av
from aiohttp import web, WSMsgType
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCRtpSender, MediaStreamTrack
from aiortc.codecs import vpx, h264

# ---------------- settings ----------------
VIDEO_FILE = "H:/Movies/Dhindora S02 (Ep.01-08) (2026) Hindi(DD5.1-224Kbps) Completed Web Series 1080p HEVC 10bit ESub.mkv"
MAX_WIDTH = 854        # output width; raise to 1280 if your CPU keeps up, lower to 640 if not
MAX_HEIGHT = 540       # output height cap (matters for portrait / tall videos)
MAX_FPS = 30
USE_H264 = True        # if the video stays blank, set this to False
LATE_DROP = 0.15       # drop video frames that are more than this many seconds late
PORT = 8080

MIN_VDT = 1.0 / MAX_FPS - 0.002
ORIGIN = time.monotonic()

# Allow higher bitrates than aiortc's conservative defaults (fine on a LAN)
for mod in (vpx, h264):
    mod.MIN_BITRATE = 1_000_000
    mod.DEFAULT_BITRATE = 3_000_000
    mod.MAX_BITRATE = 8_000_000

HTML = """
<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#000000">
<title>Watch together</title>
<style>
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html,body{margin:0;height:100%;background:#000;color:#fff;
    font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
    overflow:hidden;overscroll-behavior:none;touch-action:manipulation;
    -webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
  #stage{position:relative;width:100%;height:100vh;height:100dvh;background:#000;overflow:hidden}
  #v{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#000}
  #tap{position:absolute;inset:0;z-index:1}

  /* top + bottom control overlays */
  #top{position:absolute;left:0;right:0;top:0;z-index:4;display:flex;gap:10px;align-items:center;font-size:13px;
    padding:calc(10px + env(safe-area-inset-top,0px)) calc(14px + env(safe-area-inset-right,0px)) 28px calc(14px + env(safe-area-inset-left,0px));
    background:linear-gradient(rgba(0,0,0,.7),transparent);transition:opacity .25s}
  #role{padding:3px 8px;border-radius:10px;background:rgba(255,255,255,.2);font-size:12px;letter-spacing:.5px}
  #bar{position:absolute;left:0;right:0;bottom:0;z-index:4;display:flex;flex-direction:column;gap:2px;
    padding:30px calc(14px + env(safe-area-inset-right,0px)) calc(8px + env(safe-area-inset-bottom,0px)) calc(14px + env(safe-area-inset-left,0px));
    background:linear-gradient(transparent,rgba(0,0,0,.85));transition:opacity .25s}
  #stage.hide #bar,#stage.hide #top{opacity:0;pointer-events:none}
  #stage.hide{cursor:none}
  #stage:not(.joined) #bar,#stage:not(.joined) #top{display:none}

  /* sliders */
  .rng{-webkit-appearance:none;appearance:none;background:transparent;margin:0;height:32px;cursor:pointer;min-width:0;--p:0%}
  .rng:focus{outline:none}
  .rng::-webkit-slider-runnable-track{height:4px;border-radius:2px;
    background:linear-gradient(to right,#fff var(--p),rgba(255,255,255,.3) var(--p))}
  .rng::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;border-radius:50%;background:#fff;margin-top:-5px;border:0}
  .rng::-moz-range-track{height:4px;border-radius:2px;background:rgba(255,255,255,.3)}
  .rng::-moz-range-progress{height:4px;border-radius:2px;background:#fff}
  .rng::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#fff;border:0}
  #seek:disabled{pointer-events:none}
  #seek:disabled::-webkit-slider-thumb{width:8px;height:8px;margin-top:-2px}
  #seek:disabled::-moz-range-thumb{width:8px;height:8px}
  @media (pointer:coarse){
    .rng::-webkit-slider-runnable-track{height:5px}
    .rng::-webkit-slider-thumb{width:22px;height:22px;margin-top:-8.5px}
    .rng::-moz-range-thumb{width:22px;height:22px}
    #vol{display:none}
  }

  #seekrow{display:flex;align-items:center;gap:10px}
  #seekrow span{font-size:13px;min-width:40px;text-align:center;font-variant-numeric:tabular-nums}
  #seek{flex:1}
  #btns{display:flex;align-items:center;gap:2px}
  #btns .grow{flex:1}
  #vol{width:90px;margin-left:2px}
  .b{min-width:44px;height:44px;padding:0 6px;font-size:20px;line-height:1;background:none;border:0;
    color:#fff;border-radius:22px;cursor:pointer;font-family:inherit}
  .b.small{font-size:16px}
  .b:active{background:rgba(255,255,255,.2)}
  @media (hover:hover){.b:hover{background:rgba(255,255,255,.15)}}
  .ro{opacity:.45}
  @media (max-height:480px){
    #bar{padding-top:18px}
    .b{height:38px}
    .rng{height:26px}
  }

  /* centre widgets */
  #bigplay{position:absolute;left:50%;top:50%;width:76px;height:76px;margin:-38px 0 0 -38px;z-index:3;
    border-radius:50%;border:0;background:rgba(0,0,0,.55);color:#fff;font-size:34px;
    display:none;align-items:center;justify-content:center;cursor:pointer;padding:0 0 0 4px}
  #stage.paused.joined #bigplay{display:flex}
  #flash{position:absolute;top:50%;z-index:3;padding:12px 18px;border-radius:28px;background:rgba(0,0,0,.6);
    font-size:20px;opacity:0;pointer-events:none;transition:opacity .2s;transform:translateY(-50%);white-space:nowrap}
  #flash.on{opacity:1}
  #flash.l{left:10%}
  #flash.r{right:10%}
  #flash.c{left:50%;transform:translate(-50%,-50%)}
  #toast{position:absolute;left:50%;bottom:calc(120px + env(safe-area-inset-bottom,0px));transform:translateX(-50%);
    z-index:7;max-width:88%;padding:10px 16px;border-radius:20px;background:rgba(0,0,0,.85);font-size:14px;
    text-align:center;opacity:0;pointer-events:none;transition:opacity .2s}
  #toast.on{opacity:1}
  #spin{position:absolute;inset:0;z-index:6;display:none;flex-direction:column;align-items:center;
    justify-content:center;gap:12px;pointer-events:none;font-size:14px}
  #spin.on{display:flex}
  .ring{width:44px;height:44px;border:4px solid rgba(255,255,255,.25);border-top-color:#fff;border-radius:50%;
    animation:rot 1s linear infinite}
  @keyframes rot{to{transform:rotate(360deg)}}
  #ov{position:absolute;inset:0;z-index:9;display:flex;flex-direction:column;align-items:center;
    justify-content:center;gap:18px;background:#000;text-align:center;padding:20px}
  #ov.off{display:none}
  #ovmsg{font-size:18px;opacity:.85}
  #ovbtn{font-size:20px;padding:14px 32px;border-radius:30px;border:0;background:#fff;color:#000;
    font-weight:600;cursor:pointer;font-family:inherit}
</style>

<div id="stage">
  <video id="v" autoplay playsinline></video>
  <div id="tap"></div>
  <div id="flash"></div>
  <button id="bigplay" aria-label="Play or pause">▶</button>

  <div id="top"><b id="role"></b><span id="viewers"></span></div>

  <div id="bar">
    <div id="seekrow">
      <span id="cur">0:00</span>
      <input id="seek" class="rng" type="range" min="0" max="100" step="0.1" value="0" disabled>
      <span id="dur">0:00</span>
    </div>
    <div id="btns">
      <button class="b" id="pp" aria-label="Play or pause">▶</button>
      <button class="b small" id="back" aria-label="Back 10 seconds">↺ 10</button>
      <button class="b small" id="fwd" aria-label="Forward 10 seconds">10 ↻</button>
      <button class="b" id="mute" aria-label="Mute">🔊</button>
      <input id="vol" class="rng" type="range" min="0" max="1" step="0.05" value="1">
      <span class="grow"></span>
      <button class="b" id="pip" title="Picture in picture" aria-label="Picture in picture">⧉</button>
      <button class="b" id="fs" title="Fullscreen" aria-label="Fullscreen">⛶</button>
    </div>
  </div>

  <div id="spin"><div class="ring"></div><div>Connecting…</div></div>
  <div id="toast"></div>
  <div id="ov"><div id="ovmsg">Ready to watch?</div><button id="ovbtn">▶ Join</button></div>
</div>

<script>
const $ = id => document.getElementById(id);
const fmt = s => {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0");
};
const stage = $("stage"), v = $("v");
let ws, pc, joined = false, isHost = false, paused = false, duration = 0, gotState = false;
let dragging = false, overBar = false, hideT, toastT, flashT, tapT, lastTap = 0, wl = null, ovMode = "join";
let lastPos = 0, lastPosAt = 0, seekTarget = null, seekTargetAt = 0;
const send = o => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };

// ---------- small UI helpers ----------
function toast(t) {
  const el = $("toast"); el.textContent = t; el.classList.add("on");
  clearTimeout(toastT); toastT = setTimeout(() => el.classList.remove("on"), 2200);
}
function flash(txt, side) {
  const f = $("flash"); f.textContent = txt; f.className = side + " on";
  clearTimeout(flashT); flashT = setTimeout(() => f.classList.remove("on"), 600);
}
function setFill(r) {
  const max = parseFloat(r.max) || 1;
  r.style.setProperty("--p", (parseFloat(r.value) / max * 100) + "%");
}
function setOverlay(msg, mode) {
  const ov = $("ov");
  if (!msg) { ov.classList.add("off"); return; }
  $("ovmsg").textContent = msg;
  $("ovbtn").textContent = mode === "reload" ? "↻ Reload" : "▶ Join";
  ovMode = mode;
  ov.classList.remove("off");
  $("spin").classList.remove("on");
}
$("ovbtn").onclick = () => ovMode === "join" ? join() : location.reload();

// ---------- auto-hide controls ----------
function showBar() {
  stage.classList.remove("hide");
  clearTimeout(hideT);
  if (!joined || paused || dragging || overBar) return;   // always visible in these cases
  hideT = setTimeout(() => stage.classList.add("hide"), 3000);
}
function hideBar() {
  if (!joined || paused || dragging || overBar) return;
  clearTimeout(hideT);
  stage.classList.add("hide");
}
stage.addEventListener("pointermove", e => { if (e.pointerType === "mouse") showBar(); });
$("bar").addEventListener("pointerdown", showBar);
$("bar").addEventListener("pointerenter", () => { overBar = true; showBar(); });
$("bar").addEventListener("pointerleave", () => { overBar = false; showBar(); });
$("bar").addEventListener("click", e => { const b = e.target.closest("button"); if (b) b.blur(); });

// ---------- playback position (estimated between server updates) ----------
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
setInterval(() => { if (joined && gotState) updateUI(estPos()); }, 250);

// ---------- host-only controls ----------
function control(o) {
  if (!isHost) { toast("Only the host can control playback"); return false; }
  send(Object.assign({type: "control"}, o));
  return true;
}
function togglePlay() { control({action: paused ? "play" : "pause"}); }
function seekTo(t) {
  t = Math.min(Math.max(0, t), Math.max(0, duration - 0.5));
  if (!control({action: "seek", t: t})) return;
  seekTarget = t; seekTargetAt = Date.now();
  lastPos = t; lastPosAt = Date.now();
  updateUI(t);
}
function skip(d) {
  if (!isHost) { toast("Only the host can control playback"); return; }
  seekTo(estPos() + d);
  flash(d < 0 ? "⏪ " + (-d) + "s" : "⏩ " + d + "s", d < 0 ? "l" : "r");
}
$("pp").onclick = togglePlay;
$("bigplay").onclick = togglePlay;
$("back").onclick = () => skip(-10);
$("fwd").onclick = () => skip(10);
$("seekrow").addEventListener("pointerdown", () => { if (!isHost) toast("Only the host can control playback"); });
$("seek").oninput = () => {
  dragging = true;
  $("cur").textContent = fmt($("seek").value);   // live time while dragging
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
  $("mute").textContent = (v.muted || v.volume === 0) ? "🔇" : (v.volume < 0.5 ? "🔉" : "🔊");
  $("vol").value = v.muted ? 0 : v.volume;
  setFill($("vol"));
}
$("mute").onclick = () => { v.muted = !v.muted; if (!v.muted && v.volume === 0) v.volume = 0.5; updVol(); };
$("vol").oninput = () => { v.volume = parseFloat($("vol").value); v.muted = v.volume === 0; updVol(); };
$("vol").onchange = () => $("vol").blur();
updVol();

// ---------- fullscreen, picture-in-picture, wake lock ----------
function toggleFs() {
  const st = stage;
  if (document.fullscreenElement || document.webkitFullscreenElement) {
    (document.exitFullscreen || document.webkitExitFullscreen).call(document);
  } else if (st.requestFullscreen) st.requestFullscreen();
  else if (st.webkitRequestFullscreen) st.webkitRequestFullscreen();
  else if (v.webkitEnterFullscreen) v.webkitEnterFullscreen();   // iPhone Safari (video only)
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

// ---------- gestures on the video ----------
$("tap").addEventListener("contextmenu", e => e.preventDefault());
$("tap").addEventListener("pointerup", e => {
  if (!joined) return;
  if (e.pointerType === "mouse" && e.button !== 0) return;
  const now = Date.now(), r = $("tap").getBoundingClientRect(), x = (e.clientX - r.left) / r.width;
  if (now - lastTap < 300) {                       // double tap / double click
    clearTimeout(tapT);
    if (e.pointerType === "mouse") { lastTap = 0; toggleFs(); }
    else if (x < 0.33) { lastTap = now; skip(-10); }   // keep tapping to keep skipping
    else if (x > 0.67) { lastTap = now; skip(10); }
    else { lastTap = 0; toggleFs(); }
  } else {                                         // single tap / click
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
  if (!joined || e.ctrlKey || e.metaKey || e.altKey) return;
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
    flash("🔊 " + Math.round(v.volume * 100) + "%", "c");
  }
  else if (k === "m" || k === "M") $("mute").click();
  else if (k === "f" || k === "F") toggleFs();
  else if (k.length === 1 && k >= "0" && k <= "9") seekTo(duration * Number(k) / 10);
  else used = false;
  if (used) e.preventDefault();
});

// ---------- server state ----------
function applyState(m) {
  const wasHost = isHost, wasPaused = paused;
  duration = m.duration; isHost = m.host; paused = m.paused;
  lastPos = m.pos; lastPosAt = Date.now();
  $("seek").max = duration || 100;
  $("seek").disabled = !isHost;
  $("pp").textContent = paused ? "▶" : "⏸";
  for (const id of ["pp", "back", "fwd", "bigplay"]) $(id).classList.toggle("ro", !isHost);
  stage.classList.toggle("paused", paused);
  $("role").textContent = isHost ? "HOST" : "VIEWER";
  $("viewers").textContent = "👥 " + (m.viewers || 1);
  if (gotState && isHost && !wasHost) toast("You are now the host");
  gotState = true;
  updateUI(estPos());
  if (wasPaused !== paused) showBar();   // paused: keep visible; resumed: start hide timer
}

// ---------- connect ----------
["playing", "loadeddata", "resize"].forEach(ev =>
  v.addEventListener(ev, () => $("spin").classList.remove("on")));

async function join() {
  setOverlay(null);
  joined = true;
  stage.classList.add("joined");
  $("spin").classList.add("on");
  showBar();
  lockScreen();
  try {
    ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
    ws.onclose = () => setOverlay("Connection lost", "reload");
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
    pc = new RTCPeerConnection();
    pc.addTransceiver("video", {direction: "recvonly"});
    pc.addTransceiver("audio", {direction: "recvonly"});
    const stream = new MediaStream();
    v.srcObject = stream;
    pc.ontrack = ev => { stream.addTrack(ev.track); v.play().catch(() => {}); };
    pc.onconnectionstatechange = () => {
      if (pc.connectionState === "failed") setOverlay("Connection failed", "reload");
    };
    ws.onmessage = async e => {
      const m = JSON.parse(e.data);
      if (m.type === "answer") await pc.setRemoteDescription({type: "answer", sdp: m.sdp});
      else if (m.type === "state") applyState(m);
    };
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise(r => {
      if (pc.iceGatheringState === "complete") return r();
      pc.onicegatheringstatechange = () => pc.iceGatheringState === "complete" && r();
    });
    send({type: "offer", sdp: pc.localDescription.sdp});
  } catch (err) {
    setOverlay("Could not connect to the server", "reload");
  }
}
</script>
"""


def output_size(frame, vs):
    """
    Output size that keeps the file's ORIGINAL display aspect ratio.
    Takes the pixel aspect ratio (SAR) into account, so anamorphic files
    are not stretched, and never upscales.
    """
    # Different PyAV versions expose SAR in different places, so probe safely
    sar = None
    for obj in (frame, vs, getattr(vs, "codec_context", None)):
        v = getattr(obj, "sample_aspect_ratio", None) if obj is not None else None
        if v:
            sar = v
            break
    try:
        sar = float(sar) if sar else 1.0
    except Exception:
        sar = 1.0
    if sar <= 0:
        sar = 1.0
    dw = frame.width * sar          # display width in square pixels
    dh = float(frame.height)
    scale = min(1.0, MAX_WIDTH / dw, MAX_HEIGHT / dh)
    w = max(2, int(round(dw * scale)) // 2 * 2)
    h = max(2, int(round(dh * scale)) // 2 * 2)
    return w, h


class QueueTrack(MediaStreamTrack):
    """A track fed by the broadcaster. Drops the oldest frame if a viewer lags."""

    def __init__(self, kind, maxsize):
        super().__init__()
        self.kind = kind
        self.q = asyncio.Queue(maxsize=maxsize)

    def push(self, frame):
        if self.q.full():
            self.q.get_nowait()
        self.q.put_nowait(frame)

    async def recv(self):
        return await self.q.get()


class Broadcaster:
    """
    Audio and video are decoded in two separate threads that follow one shared
    playback clock. This keeps heavy video decoding from ever delaying audio,
    and avoids the bursty video frames that interleaved demuxing causes.
    """

    def __init__(self, path, loop):
        self.path, self.loop = path, loop
        with av.open(path) as c:
            self.duration = float(c.duration) / 1_000_000 if c.duration else 0.0
            self.has_video = bool(c.streams.video)
            self.has_audio = bool(c.streams.audio)
        self.tracks = {"video": set(), "audio": set()}

        # shared clock
        self.lock = threading.RLock()
        self.paused = False
        self.active = False        # True while at least one viewer is connected
        self.gen = 0               # bumps on every seek -> workers re-seek
        self.epoch = 0             # bumps on seek/pause/play -> audio re-anchors timestamps
        self.seek_target = 0.0
        self.base_media = 0.0      # media time at base_wall
        self.base_wall = time.monotonic()
        self.stopping = False

        self.threads = []
        if self.has_video:
            self.threads.append(threading.Thread(
                target=self._worker, args=(self._video_play,), daemon=True))
        if self.has_audio:
            self.threads.append(threading.Thread(
                target=self._worker, args=(self._audio_play,), daemon=True))

    # ---------- control (event-loop thread) ----------
    def start(self):
        for t in self.threads:
            t.start()

    def stop(self):
        self.stopping = True
        for t in self.threads:
            t.join(timeout=2)

    def _now_locked(self):
        if self.paused:
            return self.base_media
        return self.base_media + (time.monotonic() - self.base_wall)

    def media_now(self):
        with self.lock:
            return self._now_locked()

    @property
    def position(self):
        t = self.media_now()
        return min(t, self.duration) if self.duration else t

    def _seek_locked(self, t):
        self.seek_target = t
        self.base_media = t
        self.base_wall = time.monotonic()
        self.gen += 1
        self.epoch += 1

    def seek(self, t):
        if self.duration:
            t = min(t, max(0.0, self.duration - 0.2))
        t = max(0.0, t)
        with self.lock:
            self._seek_locked(t)

    def pause(self):
        with self.lock:
            if not self.paused:
                self.base_media = self._now_locked()
                self.paused = True
                self.epoch += 1

    def play(self):
        with self.lock:
            if self.paused:
                self.base_wall = time.monotonic()
                self.paused = False
                self.epoch += 1

    def _emit(self, kind, frame):
        for track in list(self.tracks[kind]):
            track.push(frame)

    def _emit_threadsafe(self, kind, frame):
        try:
            self.loop.call_soon_threadsafe(self._emit, kind, frame)
        except RuntimeError:   # loop already closed
            pass

    # ---------- worker helpers ----------
    def _worker(self, fn):
        # Never let a worker die silently: print the error and retry
        while not self.stopping:
            try:
                fn()
            except Exception:
                traceback.print_exc()
                time.sleep(1)

    def _wait_active(self):
        while not self.active and not self.stopping:
            time.sleep(0.05)
        return not self.stopping

    def _snapshot(self):
        with self.lock:
            return self.gen, self.seek_target

    def _wait_media(self, ft, gen, preview_ok):
        """
        Block until the shared clock reaches media time `ft`.
        Returns how many seconds late we are (>= 0), or None if a seek happened
        or the server is stopping. While paused, returns immediately only if
        preview_ok (used to show one still frame after seeking).
        """
        while True:
            if self.stopping or self.gen != gen:
                return None
            if self.active:
                if self.paused:
                    if preview_ok:
                        return 0.0
                else:
                    d = ft - self.media_now()
                    if d <= 0.002:
                        return max(0.0, -d)
                    time.sleep(min(d, 0.005))
                    continue
            time.sleep(0.02)

    def _finish(self, gen):
        """Reached end of file: wait for the clock to catch up, then loop to 0."""
        while not self.stopping and self.gen == gen:
            if self.duration and self.media_now() < self.duration - 0.1:
                time.sleep(0.02)
                continue
            with self.lock:
                if self.gen == gen:        # only the first worker to arrive restarts
                    self._seek_locked(0.0)
            return

    # ---------- video worker ----------
    def _video_play(self):
        c = av.open(self.path)
        try:
            vs = c.streams.video[0]
            vs.thread_type = "AUTO"          # multi-threaded decoding
            while not self.stopping:
                if not self._wait_active():
                    break
                gen, start = self._snapshot()
                c.seek(int(start * 1_000_000))
                last_v = -1.0
                shown = False
                changed = False

                for packet in c.demux(vs):
                    if self.stopping or self.gen != gen:
                        changed = True
                        break
                    for frame in packet.decode():
                        if frame.pts is None:
                            continue
                        ft = float(frame.pts * frame.time_base)
                        if ft < start - 0.001:
                            continue                      # pre-roll before the seek point
                        if ft - last_v < MIN_VDT:
                            continue                      # cap the frame rate

                        late = self._wait_media(ft, gen, preview_ok=not shown)
                        if late is None:
                            changed = True
                            break
                        if shown and late > LATE_DROP:
                            continue                      # too late: skip instead of lagging

                        w, h = output_size(frame, vs)
                        out = frame.reformat(width=w, height=h, format="yuv420p")
                        out.pts = int((time.monotonic() - late - ORIGIN) * 90000)
                        out.time_base = Fraction(1, 90000)
                        self._emit_threadsafe("video", out)
                        last_v = ft
                        shown = True
                    if changed:
                        break

                if not changed:
                    self._finish(gen)
        finally:
            c.close()

    # ---------- audio worker ----------
    def _audio_play(self):
        c = av.open(self.path)
        try:
            aus = c.streams.audio[0]
            while not self.stopping:
                if not self._wait_active():
                    break
                gen, start = self._snapshot()
                c.seek(int(start * 1_000_000))
                # resample, then cut into exact 20 ms (960-sample) Opus chunks
                resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)
                fifo = av.AudioFifo()
                a_pts = None
                epoch = None
                changed = False

                for packet in c.demux(aus):
                    if self.stopping or self.gen != gen:
                        changed = True
                        break
                    for frame in packet.decode():
                        if frame.pts is None:
                            continue
                        ft = float(frame.pts * frame.time_base)
                        if ft < start - 0.001:
                            continue

                        late = self._wait_media(ft, gen, preview_ok=False)
                        if late is None:
                            changed = True
                            break
                        if self.epoch != epoch:           # seek/pause/play happened
                            epoch = self.epoch
                            a_pts = None                  # re-anchor timestamps to wall clock

                        res = resampler.resample(frame)
                        if res is None:
                            res = []
                        elif not isinstance(res, list):
                            res = [res]
                        for r in res:
                            r.pts = None
                            fifo.write(r)
                        while True:
                            chunk = fifo.read(960)
                            if chunk is None:
                                break
                            if a_pts is None:
                                a_pts = int((time.monotonic() - late - ORIGIN) * 48000)
                            chunk.pts = a_pts
                            chunk.time_base = Fraction(1, 48000)
                            a_pts += 960
                            self._emit_threadsafe("audio", chunk)
                    if changed:
                        break

                if not changed:
                    self._finish(gen)
        finally:
            c.close()


# ---------------- clients / server ----------------
class Client:
    def __init__(self, ws):
        self.ws = ws
        self.pc = None
        self.tracks = []
        self.closed = False


clients = []     # ordered by join time; clients[0] is the host
bc = None


async def send_states():
    for i, c in enumerate(list(clients)):
        try:
            await c.ws.send_json({
                "type": "state",
                "pos": bc.position,
                "paused": bc.paused,
                "duration": bc.duration,
                "host": i == 0,
                "viewers": len(clients),
            })
        except Exception:
            pass


async def state_loop():
    while True:
        await asyncio.sleep(0.5)
        await send_states()


def add_client(client):
    clients.append(client)
    bc.active = True
    if len(clients) == 1:      # first joiner: start fresh from 0:00
        bc.play()
        bc.seek(0)


async def remove_client(client):
    if client.closed:
        return
    client.closed = True
    if client in clients:
        clients.remove(client)
    for kind, track in client.tracks:
        bc.tracks[kind].discard(track)
        track.stop()
    if client.pc:
        await client.pc.close()
    if not clients:            # everyone left: reset
        bc.active = False
        bc.play()
        bc.seek(0)
    else:
        await send_states()    # a new host may have been promoted


async def handle_offer(client, data):
    pc = RTCPeerConnection()
    client.pc = pc

    @pc.on("connectionstatechange")
    async def on_state():
        if pc.connectionState in ("failed", "closed"):
            await remove_client(client)

    if bc.has_video:
        t = QueueTrack("video", 3)
        bc.tracks["video"].add(t)
        client.tracks.append(("video", t))
        pc.addTrack(t)
    if bc.has_audio:
        t = QueueTrack("audio", 25)
        bc.tracks["audio"].add(t)
        client.tracks.append(("audio", t))
        pc.addTrack(t)

    await pc.setRemoteDescription(RTCSessionDescription(sdp=data["sdp"], type="offer"))

    # Prefer H.264: far cheaper to encode in aiortc than VP8
    if USE_H264:
        try:
            codecs = RTCRtpSender.getCapabilities("video").codecs
            h264_codecs = [c for c in codecs if c.mimeType == "video/H264"]
            others = [c for c in codecs if c.mimeType != "video/H264"]
            for tr in pc.getTransceivers():
                if tr.kind == "video" and h264_codecs:
                    tr.setCodecPreferences(h264_codecs + others)
        except Exception as e:
            print("codec preference failed:", e)

    await pc.setLocalDescription(await pc.createAnswer())
    await client.ws.send_json({"type": "answer", "sdp": pc.localDescription.sdp})


def handle_control(data):
    action = data.get("action")
    if action == "seek":
        bc.seek(float(data["t"]))
    elif action == "pause":
        bc.pause()
    elif action == "play":
        bc.play()


async def index(request):
    return web.Response(text=HTML, content_type="text/html")


async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    client = Client(ws)
    add_client(client)
    await send_states()
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if data.get("type") == "offer":
                await handle_offer(client, data)
            elif data.get("type") == "control" and clients and clients[0] is client:
                handle_control(data)     # only the host may control playback
                await send_states()
    finally:
        await remove_client(client)
    return ws


async def on_startup(app):
    global bc
    bc = Broadcaster(VIDEO_FILE, asyncio.get_running_loop())
    bc.start()
    app["state_task"] = asyncio.create_task(state_loop())


async def on_shutdown(app):
    app["state_task"].cancel()
    for c in list(clients):
        await remove_client(c)
    bc.stop()


app = web.Application()
app.on_startup.append(on_startup)
app.on_shutdown.append(on_shutdown)
app.router.add_get("/", index)
app.router.add_get("/ws", ws_handler)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=PORT)