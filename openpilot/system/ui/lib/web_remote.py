"""Headless web remote for the raylib UI.

The UI renders on raylib's headless backend (a CPU framebuffer, no display). This streams those frames to
browsers as JPEG over a WebSocket and feeds their touches back in as raylib input. The page is a PWA, so
Android's Chrome can install it as an app.

Chrome installs a PWA only from a secure origin, so the page is served over HTTPS with a certificate signed by
a CA this module creates on first start (CERT_DIR). Install that CA on the phone once (download it from
http://<board>:HTTP_PORT/ca.crt), then open https://<board>:HTTPS_PORT and "Install app".

Anyone who can reach the ports can drive the UI: keep them on the board's hotspot or a trusted LAN.
"""
import asyncio
import base64
import datetime
import hashlib
import io
import ipaddress
import json
import os
import socket
import ssl
import struct
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import raylib_nb as rl
from PIL import Image

from openpilot.common.swaglog import cloudlog

HTTPS_PORT = int(os.getenv("WEB_REMOTE_PORT", "8443"))
HTTP_PORT = int(os.getenv("WEB_REMOTE_HTTP_PORT", "8080"))
STREAM_FPS = float(os.getenv("WEB_REMOTE_FPS", os.getenv("FPS", "30")))  # default: every frame the UI renders
JPEG_QUALITY = int(os.getenv("WEB_REMOTE_QUALITY", "75"))
# frames per viewer sent but not yet acked. More hides a long round trip (e.g. a Cloudflare tunnel) at the cost of
# up to that many frames of extra lag on a slow link; 1 = lowest latency
INFLIGHT = max(int(os.getenv("WEB_REMOTE_INFLIGHT", "6")), 1)  # 30 fps through a ~165 ms round trip needs ~5
ACK_TIMEOUT = 2.  # seconds without an ack before assuming the acks were lost and sending again
MAX_WRITE_BUFFER = 512 * 1024  # bytes queued for a viewer before frames are skipped
CERT_DIR = Path(os.getenv("WEB_REMOTE_CERT_DIR", "/data/webui"))
STATIC_DIR = Path(__file__).parent / "web_remote_static"
ICON_SRC = Path(__file__).parents[3] / "sunnypilot/selfdrive/assets/logo.png"

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_SLOTS = 2
CERT_CHECK_INTERVAL = 60.  # seconds between checks that the certificate still covers the board's addresses

CONTENT_TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".webmanifest": "application/manifest+json",
  ".png": "image/png",
}


# ---------- input ----------

class RemoteInput:
  """Stands in for raylib's mouse/touch functions, fed by browser pointer events.

  Mirrors raylib's polling: pressed/released are true for one poll after the change. Each poll applies queued
  moves up to and including one press or release, so a quick tap is never collapsed into nothing.
  """
  def __init__(self, scale: float):
    self._scale = scale
    self._lock = threading.Lock()
    self._queue: list[tuple[int, str, float, float]] = []
    self._pos = [(0.0, 0.0)] * MAX_SLOTS
    self._down = [False] * MAX_SLOTS
    self._pressed = [False] * MAX_SLOTS
    self._released = [False] * MAX_SLOTS

  def install(self):
    rl.poll_input_events = self.poll_input_events
    rl.get_touch_position = self.get_touch_position
    rl.get_mouse_position = self.get_mouse_position
    rl.is_mouse_button_down = self.is_mouse_button_down
    rl.is_mouse_button_pressed = self.is_mouse_button_pressed  # noqa: TID251
    rl.is_mouse_button_released = self.is_mouse_button_released  # noqa: TID251
    rl.get_mouse_wheel_move = lambda: 0.0

  def push(self, slot: int, kind: str, x: float, y: float):
    """x, y in framebuffer pixels"""
    if 0 <= slot < MAX_SLOTS and kind in ("d", "m", "u"):
      with self._lock:
        self._queue.append((slot, kind, x, y))

  def release_all(self):
    with self._lock:
      for slot in range(MAX_SLOTS):
        if self._down[slot]:
          self._queue.append((slot, "u", *self._pos[slot]))

  def poll_input_events(self):
    with self._lock:
      self._pressed = [False] * MAX_SLOTS
      self._released = [False] * MAX_SLOTS
      while self._queue:
        slot, kind, x, y = self._queue.pop(0)
        self._pos[slot] = (x, y)
        if kind == "d" and not self._down[slot]:
          self._down[slot] = self._pressed[slot] = True
          break
        if kind == "u" and self._down[slot]:
          self._down[slot] = False
          self._released[slot] = True
          break

  # the UI's touch thread divides touch positions by the scale; raylib's mouse scale makes mouse positions
  # already unscaled
  def get_touch_position(self, slot: int):
    x, y = self._pos[slot] if 0 <= slot < MAX_SLOTS else (0.0, 0.0)
    return rl.Vector2(x, y)

  def get_mouse_position(self):
    x, y = self._pos[0]
    return rl.Vector2(x / self._scale, y / self._scale)

  def is_mouse_button_down(self, button: int) -> bool:
    return 0 <= button < MAX_SLOTS and self._down[button]

  def is_mouse_button_pressed(self, button: int) -> bool:
    return 0 <= button < MAX_SLOTS and self._pressed[button]

  def is_mouse_button_released(self, button: int) -> bool:
    return 0 <= button < MAX_SLOTS and self._released[button]


# ---------- certificates ----------

def _local_addresses() -> tuple[set[str], set[str]]:
  """(DNS names, IP addresses) the board can be reached at"""
  host = socket.gethostname()
  names = {host, f"{host}.local", "localhost"}
  ips = {"127.0.0.1"}
  try:
    out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2).stdout
    ips.update(a for a in out.split() if ":" not in a)
  except Exception:
    pass
  return names, ips


def _ensure_ca():
  from cryptography import x509
  from cryptography.hazmat.primitives import hashes, serialization
  from cryptography.hazmat.primitives.asymmetric import ec
  from cryptography.x509.oid import NameOID

  key_path, crt_path = CERT_DIR / "ca.key", CERT_DIR / "ca.crt"
  if key_path.exists() and crt_path.exists():
    key = serialization.load_pem_private_key(key_path.read_bytes(), None)
    return key, x509.load_pem_x509_certificate(crt_path.read_bytes())

  CERT_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
  key = ec.generate_private_key(ec.SECP256R1())
  name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"sunnypilot web remote CA ({socket.gethostname()})")])
  now = datetime.datetime.now(datetime.UTC)
  crt = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=3650))
         .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                      key_encipherment=False, data_encipherment=False, key_agreement=False,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
         .sign(key, hashes.SHA256()))
  key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
  key_path.chmod(0o600)
  crt_path.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
  return key, crt


def ensure_server_cert() -> tuple[Path, Path]:
  """Server certificate for the board's current names and addresses, reissued when they change."""
  from cryptography import x509
  from cryptography.hazmat.primitives import hashes, serialization
  from cryptography.hazmat.primitives.asymmetric import ec
  from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

  key_path, crt_path = CERT_DIR / "server.key", CERT_DIR / "server.crt"
  names, ips = _local_addresses()
  now = datetime.datetime.now(datetime.UTC)
  if key_path.exists() and crt_path.exists():
    crt = x509.load_pem_x509_certificate(crt_path.read_bytes())
    san = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    have_names = set(san.get_values_for_type(x509.DNSName))
    have_ips = {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    if names <= have_names and ips <= have_ips and crt.not_valid_after_utc - now > datetime.timedelta(days=30):
      return crt_path, key_path
    names |= have_names  # keep addresses the phone may still use

  ca_key, ca_crt = _ensure_ca()
  key = ec.generate_private_key(ec.SECP256R1())
  san_list = [x509.DNSName(n) for n in sorted(names)] + [x509.IPAddress(ipaddress.ip_address(a)) for a in sorted(ips)]
  crt = (x509.CertificateBuilder()
         .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, socket.gethostname())]))
         .issuer_name(ca_crt.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=397))
         .add_extension(x509.SubjectAlternativeName(san_list), critical=False)
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
         .sign(ca_key, hashes.SHA256()))
  key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
  key_path.chmod(0o600)
  crt_path.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
  cloudlog.warning(f"web remote: issued server certificate for {sorted(names)} {sorted(ips)}")
  return crt_path, key_path


# ---------- static files ----------

def _load_static() -> dict[str, tuple[bytes, str]]:
  files = {}
  for f in STATIC_DIR.iterdir():
    if f.is_file() and f.suffix in CONTENT_TYPES:
      files["/" + f.name] = (f.read_bytes(), CONTENT_TYPES[f.suffix])
  files["/"] = files["/index.html"]
  try:
    logo = Image.open(ICON_SRC).convert("RGBA")
    for size in (192, 512):
      # maskable icons are cropped to a circle: keep the logo inside the middle 70%
      icon = Image.new("RGBA", (size, size), (0, 0, 0, 255))
      inner = round(size * 0.7)
      scaled = logo.copy()
      scaled.thumbnail((inner, inner), Image.Resampling.LANCZOS)
      icon.alpha_composite(scaled, ((size - scaled.width) // 2, (size - scaled.height) // 2))
      buf = io.BytesIO()
      icon.save(buf, "PNG")
      files[f"/icon-{size}.png"] = (buf.getvalue(), "image/png")
  except Exception:
    cloudlog.exception("web remote: failed to make icons")
  return files


# ---------- server ----------

class _Client:
  def __init__(self, writer: asyncio.StreamWriter):
    self.writer = writer
    self.inflight = 0  # frames sent but not yet acked: the client acks each frame it draws
    self.last_ack = time.monotonic()
    self.sent = 0  # frames sent, for the stats the page shows


class WebRemote:
  def __init__(self, width: int, height: int, scale: float):
    self._width, self._height = width, height  # framebuffer size
    self.input = RemoteInput(scale)
    self._clients: set[_Client] = set()
    self._frame_lock = threading.Lock()
    self._frame: np.ndarray | None = None
    self._frame_event = threading.Event()
    self._last_capture = 0.
    self._ui_frames = 0  # frames the UI rendered, for the stats the page shows
    self._loop: asyncio.AbstractEventLoop | None = None
    self._static: dict[str, tuple[bytes, str]] = {}
    self._ca_pem = b""
    self._tasks: set[asyncio.Task] = set()

  # called from the render thread
  def has_clients(self) -> bool:
    return bool(self._clients)

  def capture(self):
    """Hand the current framebuffer to the encoder, at most STREAM_FPS times a second. Called once per rendered frame."""
    self._ui_frames += 1
    now = time.monotonic()
    # 10% slack: when the UI renders at the stream rate, frame jitter would otherwise skip every other frame
    if not self._clients or now - self._last_capture < 0.9 / STREAM_FPS:
      return
    self._last_capture = now
    with self._frame_lock:
      self._frame = rl.cpu.screen().copy()
    self._frame_event.set()

  def start(self):
    self.input.install()
    self._static = _load_static()
    threading.Thread(target=self._encode_thread, daemon=True, name="web_remote_encode").start()
    threading.Thread(target=self._server_thread, daemon=True, name="web_remote_server").start()

  def _encode_thread(self):
    while True:
      self._frame_event.wait()
      self._frame_event.clear()
      with self._frame_lock:
        frame, self._frame = self._frame, None
      if frame is None or self._loop is None:
        continue
      img = Image.frombuffer("RGBA", (frame.shape[1], frame.shape[0]), frame, "raw", "RGBA", 0, -1)  # rows are bottom up
      buf = io.BytesIO()
      img.convert("RGB").save(buf, "JPEG", quality=JPEG_QUALITY)
      asyncio.run_coroutine_threadsafe(self._broadcast(buf.getvalue()), self._loop)

  async def _broadcast(self, jpeg: bytes):
    frame = _ws_frame(0x2, jpeg)
    now = time.monotonic()
    for client in list(self._clients):
      if client.inflight >= INFLIGHT:
        if now - client.last_ack < ACK_TIMEOUT:
          continue
        client.inflight = 0  # acks lost: start over rather than stall
      try:
        if client.writer.transport.get_write_buffer_size() > MAX_WRITE_BUFFER:
          continue  # the link can't keep up: drop this frame rather than queue lag
        client.writer.write(frame)
      except Exception:
        self._clients.discard(client)
        continue
      client.inflight += 1
      client.sent += 1

  def _server_thread(self):
    self._loop = asyncio.new_event_loop()
    asyncio.set_event_loop(self._loop)
    self._loop.run_until_complete(self._serve())

  async def _serve(self):
    servers = [await asyncio.start_server(self._handle, "0.0.0.0", HTTP_PORT, reuse_address=True)]
    try:
      crt, key = ensure_server_cert()
      self._ca_pem = (CERT_DIR / "ca.crt").read_bytes()
      ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
      ctx.load_cert_chain(crt, key)
      servers.append(await asyncio.start_server(self._handle, "0.0.0.0", HTTPS_PORT, ssl=ctx, reuse_address=True))
      self._tasks.add(asyncio.create_task(self._refresh_cert(ctx)))
    except Exception:
      cloudlog.exception("web remote: HTTPS disabled")
    cloudlog.warning(f"web remote: serving on http :{HTTP_PORT}, https :{HTTPS_PORT}")
    self._tasks.add(asyncio.create_task(self._send_stats()))
    await asyncio.gather(*(s.serve_forever() for s in servers))

  async def _send_stats(self):
    # once a second: the UI's render rate and the frames sent to each viewer, for the page's FPS overlay
    last_ui, last_t = self._ui_frames, time.monotonic()
    while True:
      await asyncio.sleep(1.)
      now, ui = time.monotonic(), self._ui_frames
      dt = now - last_t
      ui_fps = (ui - last_ui) / dt
      last_ui, last_t = ui, now
      for client in list(self._clients):
        stats = {"t": "stats", "ui": round(ui_fps, 1), "sent": round(client.sent / dt, 1)}
        client.sent = 0
        try:
          client.writer.write(_ws_frame(0x1, json.dumps(stats).encode()))
        except Exception:
          self._clients.discard(client)

  async def _refresh_cert(self, ctx: ssl.SSLContext):
    # the board joins other networks: reissue the certificate when its addresses change. New handshakes pick it up
    while True:
      await asyncio.sleep(CERT_CHECK_INTERVAL)
      try:
        crt, key = await asyncio.get_running_loop().run_in_executor(None, ensure_server_cert)
        ctx.load_cert_chain(crt, key)
      except Exception:
        cloudlog.exception("web remote: certificate refresh failed")

  async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
      head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
      lines = head.decode("latin-1").split("\r\n")
      method, path, _ = lines[0].split(" ", 2)
      headers = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
      path = path.split("?", 1)[0]
      if path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
        await self._websocket(reader, writer, headers)
        return
      if method not in ("GET", "HEAD"):
        self._respond(writer, 405, b"", "text/plain")
      elif path == "/ca.crt" and self._ca_pem:
        self._respond(writer, 200, self._ca_pem, "application/x-x509-ca-cert",
                      {"Content-Disposition": 'attachment; filename="sunnypilot-web-remote-ca.crt"'})
      elif path in self._static:
        body, ctype = self._static[path]
        self._respond(writer, 200, body if method == "GET" else b"", ctype, {"Cache-Control": "no-store"})
      else:
        self._respond(writer, 404, b"not found", "text/plain")
      await writer.drain()
    except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, ssl.SSLError, ValueError):
      pass
    finally:
      if not writer.is_closing():
        writer.close()

  @staticmethod
  def _respond(writer, status: int, body: bytes, ctype: str, extra: dict | None = None):
    reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed"}.get(status, "")
    hdrs = {"Content-Type": ctype, "Content-Length": str(len(body)), "Connection": "close", **(extra or {})}
    writer.write(f"HTTP/1.1 {status} {reason}\r\n".encode() + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()).encode()
                 + b"\r\n" + body)

  async def _websocket(self, reader, writer, headers):
    accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
    writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
                  f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
    writer.write(_ws_frame(0x1, json.dumps({"t": "hello", "w": self._width, "h": self._height}).encode()))
    await writer.drain()
    client = _Client(writer)
    self._clients.add(client)
    cloudlog.warning(f"web remote: client connected ({len(self._clients)})")
    try:
      while True:
        opcode, payload = await _ws_read(reader)
        if opcode == 0x8:  # close
          break
        if opcode == 0x9:  # ping
          writer.write(_ws_frame(0xA, payload))
        elif opcode == 0x1:
          self._on_message(client, payload)
        await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError, ValueError):
      pass
    finally:
      self._clients.discard(client)
      if not self._clients:
        self.input.release_all()
      cloudlog.warning(f"web remote: client disconnected ({len(self._clients)})")

  def _on_message(self, client: _Client, payload: bytes):
    try:
      msg = json.loads(payload)
    except ValueError:
      return
    kind = msg.get("t")
    if kind == "ack":
      client.inflight = max(client.inflight - 1, 0)
      client.last_ack = time.monotonic()
    elif kind in ("d", "m", "u"):
      x = min(max(float(msg["x"]), 0.), 1.) * self._width
      y = min(max(float(msg["y"]), 0.), 1.) * self._height
      self.input.push(int(msg.get("s", 0)), kind, x, y)


def _ws_frame(opcode: int, payload: bytes) -> bytes:
  n = len(payload)
  if n < 126:
    header = struct.pack("!BB", 0x80 | opcode, n)
  elif n < 1 << 16:
    header = struct.pack("!BBH", 0x80 | opcode, 126, n)
  else:
    header = struct.pack("!BBQ", 0x80 | opcode, 127, n)
  return header + payload


async def _ws_read(reader: asyncio.StreamReader) -> tuple[int, bytes]:
  """Read one message (control frames and unfragmented data frames; fragments are joined)."""
  data = b""
  while True:
    b0, b1 = await reader.readexactly(2)
    opcode, fin, n = b0 & 0x0F, b0 & 0x80, b1 & 0x7F
    if n == 126:
      n = struct.unpack("!H", await reader.readexactly(2))[0]
    elif n == 127:
      n = struct.unpack("!Q", await reader.readexactly(8))[0]
    if n > 1 << 20:
      raise ValueError("websocket frame too large")
    mask = await reader.readexactly(4) if b1 & 0x80 else b""
    payload = await reader.readexactly(n)
    if mask:
      payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
    if opcode >= 0x8:  # control frames may come between fragments
      return opcode, payload
    data += payload
    if fin:
      return opcode or 0x1, data
