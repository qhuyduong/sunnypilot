// sunnypilot web remote: draws the UI frames the board streams, sends touches back.
"use strict";

const HTTPS_PORT = 8443;
const canvas = document.getElementById("screen");
const ctx = canvas.getContext("2d");
const status = document.getElementById("status");
const message = document.getElementById("message");

let ws = null;
let frameW = 0, frameH = 0;   // UI framebuffer size, from the board's hello
let view = { x: 0, y: 0, w: 0, h: 0 };  // where the frame is drawn, in canvas pixels
let lastBitmap = null;
let retryDelay = 500;

// FPS overlay: on by default; open the page once with ?fps=0 to hide it, ?fps=1 to show it (remembered, also in the app)
// an older cached index.html has no overlay element: make one rather than break the page
const fpsEl = document.getElementById("fps") || document.body.appendChild(Object.assign(document.createElement("div"), { id: "fps" }));
if (!document.getElementById("fps-style")) {
  const st = document.createElement("style");
  st.id = "fps-style";
  st.textContent = "#fps{position:fixed;top:6px;right:8px;padding:2px 6px;border-radius:4px;background:rgba(0,0,0,.55);" +
                   "color:#8f8;font:12px ui-monospace,monospace;pointer-events:none;white-space:pre;z-index:10}#fps[hidden]{display:none}";
  document.head.appendChild(st);
}
const fpsParam = new URLSearchParams(location.search).get("fps");
if (fpsParam !== null) localStorage.setItem("showFps", fpsParam === "0" ? "0" : "1");
fpsEl.hidden = localStorage.getItem("showFps") === "0";
let drawn = 0, lastFpsTime = performance.now(), boardStats = null;

function updateFps() {
  if (fpsEl.hidden) return;
  const now = performance.now();
  const fps = drawn * 1000 / (now - lastFpsTime);
  drawn = 0;
  lastFpsTime = now;
  let text = `${fps.toFixed(1)} fps`;
  if (boardStats) text += `  sent ${boardStats.sent.toFixed(1)}  UI ${boardStats.ui.toFixed(1)}`;
  fpsEl.textContent = text;
}
setInterval(updateFps, 1000);

if (!window.isSecureContext) {
  const url = `https://${location.hostname}:${HTTPS_PORT}/`;
  const link = document.getElementById("https-link");
  link.href = url;
  link.textContent = url;
  document.getElementById("setup").hidden = false;
} else if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

function showStatus(text) {
  message.textContent = text;
  status.classList.remove("hidden");
}

function resize() {
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(window.innerWidth * dpr);
  canvas.height = Math.round(window.innerHeight * dpr);
  layout();
  if (lastBitmap) draw(lastBitmap);
}

function layout() {
  if (!frameW || !frameH) return;
  const s = Math.min(canvas.width / frameW, canvas.height / frameH);
  view.w = frameW * s;
  view.h = frameH * s;
  view.x = (canvas.width - view.w) / 2;
  view.y = (canvas.height - view.h) / 2;
}

function draw(bitmap) {
  ctx.fillStyle = "#000";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.imageSmoothingEnabled = true;
  ctx.drawImage(bitmap, view.x, view.y, view.w, view.h);
}

function connect() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}/ws`);
  ws.binaryType = "blob";
  ws.onopen = () => { retryDelay = 500; };
  ws.onmessage = async (ev) => {
    if (typeof ev.data === "string") {
      const msg = JSON.parse(ev.data);
      if (msg.t === "hello") { frameW = msg.w; frameH = msg.h; layout(); }
      else if (msg.t === "stats") boardStats = msg;
      return;
    }
    try {
      const bitmap = await createImageBitmap(ev.data);
      if (lastBitmap) lastBitmap.close();
      lastBitmap = bitmap;
      draw(bitmap);
      drawn++;
      status.classList.add("hidden");
    } finally {
      if (ws && ws.readyState === WebSocket.OPEN) ws.send('{"t":"ack"}');
    }
  };
  ws.onclose = () => {
    ws = null;
    boardStats = null;
    activePointers.clear();
    showStatus("Disconnected, reconnecting…");
    setTimeout(connect, retryDelay);
    retryDelay = Math.min(retryDelay * 2, 5000);
  };
  ws.onerror = () => { if (ws) ws.close(); };
}

// ---- touch input: up to two pointers, mapped to the board's touch slots ----
const activePointers = new Map();  // pointerId -> slot
const pendingMoves = new Map();    // slot -> {x, y}
let moveScheduled = false;

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
}

function toFrame(ev) {
  const dpr = window.devicePixelRatio || 1;
  return { x: (ev.clientX * dpr - view.x) / view.w, y: (ev.clientY * dpr - view.y) / view.h };
}

function freeSlot() {
  const used = new Set(activePointers.values());
  for (const s of [0, 1]) if (!used.has(s)) return s;
  return -1;
}

canvas.addEventListener("pointerdown", (ev) => {
  if (!view.w) return;
  const p = toFrame(ev);
  if (p.x < 0 || p.x > 1 || p.y < 0 || p.y > 1) return;
  const slot = freeSlot();
  if (slot < 0) return;
  activePointers.set(ev.pointerId, slot);
  canvas.setPointerCapture(ev.pointerId);
  send({ t: "d", s: slot, x: p.x, y: p.y });
  ev.preventDefault();
});

canvas.addEventListener("pointermove", (ev) => {
  const slot = activePointers.get(ev.pointerId);
  if (slot === undefined) return;
  pendingMoves.set(slot, toFrame(ev));
  if (!moveScheduled) {
    moveScheduled = true;
    requestAnimationFrame(() => {
      moveScheduled = false;
      for (const [s, p] of pendingMoves) send({ t: "m", s, x: p.x, y: p.y });
      pendingMoves.clear();
    });
  }
  ev.preventDefault();
});

function pointerEnd(ev) {
  const slot = activePointers.get(ev.pointerId);
  if (slot === undefined) return;
  activePointers.delete(ev.pointerId);
  pendingMoves.delete(slot);
  const p = toFrame(ev);
  send({ t: "u", s: slot, x: p.x, y: p.y });
  ev.preventDefault();
}
canvas.addEventListener("pointerup", pointerEnd);
canvas.addEventListener("pointercancel", pointerEnd);
canvas.addEventListener("contextmenu", (ev) => ev.preventDefault());

// keep the phone's screen on while the app is visible
let wakeLock = null;
async function keepAwake() {
  try {
    if ("wakeLock" in navigator && document.visibilityState === "visible") {
      wakeLock = await navigator.wakeLock.request("screen");
    }
  } catch (e) { /* not allowed: ignore */ }
}
document.addEventListener("visibilitychange", keepAwake);

window.addEventListener("resize", resize);
resize();
keepAwake();
connect();
