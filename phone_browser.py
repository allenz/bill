"""Phone browser: watch (and lightly use) the shared Chrome session from a
phone.

Chrome itself and its CDP connection live in browser_session.py: one shared
``BrowserSession`` (owned by chrome-remote.service, a headless Chrome with a
persistent profile so logins survive restarts) that the phone viewer here —
and any future in-app agent — attach to.  Several clients may watch at once;
only one may hold the serial control lock (input ownership) at a time.

/phone-browser shows a live JPEG screencast of the page over the app's
websocket and forwards taps, drags, wheel scrolls and a small on-screen
keyboard to the shared session.  No GPU is used, so this coexists happily
with the LLM workloads on the RTX card.

Env overrides: PHONE_BROWSER_HOME, PHONE_DEBUG_PORT, PB_IDLE_TIMEOUT
(see browser_session).
"""

import asyncio
import json
import logging
import uuid

from quart import Blueprint, Response, render_template_string, session, websocket

from browser_session import get_session

bp = Blueprint("phone_browser", __name__)

log = logging.getLogger("phone_browser")
log.setLevel(logging.INFO)
if not log.handlers:
    _pb_h = logging.StreamHandler()
    _pb_h.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s phone_browser: %(message)s'))
    log.addHandler(_pb_h)
    log.propagate = False

# ---------------------------------------------------------------- page

PAGE_JS = r"""
const $ = id => document.getElementById(id);
const screen = $("screen"), status = $("status"), kb = $("kb");
let frameUrl = null, mode = "tap", homeUrl = "", page = "q", shift = false;
let ws = null, dims = "";
const send = o => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); };

function connect() {
  ws = new WebSocket((location.protocol == "https:" ? "wss://" : "ws://")
                     + location.host + "/ws/phone-browser");
  ws.binaryType = "arraybuffer";   // default is "blob" — without this every
                                   // frame is dropped and the screen stays blank
  ws.onopen = () => { if (!status.textContent.startsWith("connected"))
    status.textContent = "connecting to chrome…"; };
  ws.onclose = e => {
    // reconnect in place: the last frame stays on screen
    if (e.code === 1008) { setTimeout(connect, 15000); return; }  // busy
    if (!/^(connected|waiting|chrome|🔒)/.test(status.textContent))
      status.textContent = "disconnected — reconnecting…";
    setTimeout(connect, 2000);
  };
  const dispatch = m => {
    if (m.t === "ready")   { dims = m.w + "×" + m.h;
      status.textContent = "connected · " + dims; homeUrl = m.home; }
    if (m.t === "starting") status.textContent = m.msg || "waiting for chrome…";
    if (m.t === "busy")     {  // shared session: who holds the input lock
      if (m.who) status.textContent = "🔒 " + m.who;
      else if (status.textContent.startsWith("🔒"))
        status.textContent = dims ? "connected · " + dims : "connected";
    }
    if (m.t === "closed")   status.textContent = "chrome gone — retrying…";
  };
  const asText = u8 => { try { dispatch(JSON.parse(new TextDecoder().decode(u8))); }
                         catch {} };
  const asFrame = (u8, buf) => {   // [1, frameId 4B][image]
    if (frameUrl) URL.revokeObjectURL(frameUrl);
    // Chrome usually sends JPEG; the first frame can be PNG
    const type = u8[5] === 0x89 ? "image/png" : "image/jpeg";
    frameUrl = URL.createObjectURL(new Blob([buf], { type }));
    screen.src = frameUrl;
  };
  ws.onmessage = e => {
    if (e.data instanceof ArrayBuffer) {
      const u8 = new Uint8Array(e.data);
      if (u8[0] !== 1) { asText(u8); return; }  // JSON sent as binary
      asFrame(u8, u8.buffer.slice(5));
    } else if (e.data instanceof Blob) {
      e.data.arrayBuffer().then(b => {
        const u8 = new Uint8Array(b);
        if (u8[0] !== 1) { asText(u8); return; }
        asFrame(u8, b.slice(5));
      });
    } else {
      try { dispatch(JSON.parse(e.data)); } catch {}
    }
  };
}
connect();
// keep the connection warm through idle proxies (nginx cuts idle WSS; some
// carrier middleboxes do it in seconds)
setInterval(() => send({ t: "ping" }), 3000);

$("bb").onclick = () => send({ t: "back" });
$("rr").onclick = () => send({ t: "reload" });
$("hh").onclick = () => homeUrl && send({ t: "goto", url: homeUrl });
$("go").onclick = () => { let u = $("goto").value.trim(); if (!u) return;
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(u)) u = "https://" + u;
  send({ t: "goto", url: u }); $("goto").blur(); };
$("goto").addEventListener("keydown", e => { if (e.key === "Enter") $("go").click(); });
$("mode").onclick = () => { mode = mode === "tap" ? "drag" : "tap";
  $("mode").textContent = mode === "tap" ? "👆" : "✋"; };
$("ky").onclick = () => { const on = kb.style.display !== "block";
  kb.style.display = on ? "block" : "none"; if (on) drawKB(); };

// pointer: tap = click, drag = wheel scroll (real mouse drag in ✋ mode)
let last = null;
function toChrome(e) {
  const r = screen.getBoundingClientRect();
  return { x: Math.round((e.clientX - r.left) * screen.naturalWidth / r.width),
           y: Math.round((e.clientY - r.top) * screen.naturalHeight / r.height) };
}
screen.addEventListener("pointerdown", e => {
  screen.setPointerCapture(e.pointerId);
  last = { ...toChrome(e), sx: e.clientX, sy: e.clientY, t: performance.now() }; });
screen.addEventListener("pointermove", e => {
  if (!last) return;
  const p = toChrome(e);
  if (mode === "drag") send({ t: "move", x: p.x, y: p.y });
  else { const dy = Math.round(p.y - last.y);
         if (Math.abs(dy) >= 2) send({ t: "wheel", x: last.x, y: last.y, dy }); }
  last = p; });
screen.addEventListener("pointerup", e => {
  if (!last) return;
  const p = toChrome(e);
  const moved = Math.hypot(e.clientX - last.sx, e.clientY - last.sy);
  if (mode === "tap" && moved < 12 && performance.now() - last.t < 500)
    send({ t: "click", x: p.x, y: p.y });
  else if (mode === "drag") send({ t: "up", x: p.x, y: p.y });
  last = null; });
screen.addEventListener("pointercancel", () => {
  if (last && mode === "drag") send({ t: "up", x: last.x, y: last.y });
  last = null; });

// ---- virtual keyboard ----------------------------------------------------
const KROWS = {
  q: ["qwertyuiop", "asdfghjkl", "zxcvbnm"],
  d: ["1234567890"],
  s: [".-/_?&%()+,"],
};
function keyLabel(k) {
  if (k === " ") return "␣";
  if (k === "Backspace") return "⌫";
  if (k === "Enter") return "⏎";
  return shift && /^[a-z]$/.test(k) ? k.toUpperCase() : k;
}
function drawKB() {
  kb.innerHTML = "";
  for (const row of KROWS[page]) {
    const r = el("div"); r.className = "row";
    for (const k of row) r.append(keyBtn(k));
    kb.append(r);
  }
  const foot = el("div"); foot.className = "row";
  if (page === "q") {
    foot.append(chip("⇪", () => { shift = !shift; drawKB(); }));
    foot.append(chip("␣", () => send({ t: "key", c: " " })));
    foot.append(chip("⏎", () => send({ t: "key", k: "Enter" })));
    foot.append(chip("⌫", () => send({ t: "key", k: "Backspace" })));
  } else {
    foot.append(chip("123", () => { page = page === "d" ? "s" : "d"; drawKB(); }));
    foot.append(chip("AB", () => { page = "q"; shift = false; drawKB(); }));
    foot.append(chip("⏎", () => send({ t: "key", k: "Enter" })));
    foot.append(chip("⌫", () => send({ t: "key", k: "Backspace" })));
  }
  kb.append(foot);
}
function el(t) { return document.createElement(t); }
function keyBtn(k) {
  const b = el("button");
  b.textContent = keyLabel(k);
  b.onclick = () => { if (k === "Backspace" || k === "Enter") send({ t: "key", k });
    else send({ t: "key", c: shift && /^[a-z]$/.test(k) ? k.toUpperCase() : k }); };
  return b;
}
function chip(label, fn) {
  const b = el("button"); b.className = "wide"; b.textContent = label;
  b.onclick = fn;
  return b;
}
"""

PAGE_HTML = """<!doctype html><html><head><meta charset=utf8>
<meta name=viewport content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>phone browser</title>
<style>
:root{color-scheme:dark}
body{margin:0;background:#111;color:#ddd;font-family:system-ui,sans-serif;
     display:flex;flex-direction:column;height:100dvh}
#bar{display:flex;gap:5px;align-items:center;padding:6px;background:#1b1b1b}
#bar button{background:#2a2a2a;border:0;color:#ddd;border-radius:6px;
     padding:8px 10px;font-size:15px;touch-action:manipulation}
#goto{flex:1;min-width:50px;background:#222;border:1px solid #333;color:#ddd;
     border-radius:6px;padding:8px;font-size:14px}
#stage{flex:1;display:flex;align-items:center;justify-content:center;
     overflow:hidden;background:#000;min-height:0}
#screen{max-width:100%;max-height:100%;touch-action:none;display:block}
#status{font-size:12px;color:#888;padding:2px 6px;background:#141414}
#kb{display:none;background:#1b1b1b;padding:2px 4px 6px}
#kb .row{display:flex;justify-content:center;gap:3px;margin:3px 0}
#kb button{flex:1;min-width:0;background:#2a2a2a;border:0;color:#ddd;
     border-radius:5px;padding:11px 0;font-size:14px;touch-action:manipulation}
#kb button.wide{flex:2}
</style></head><body>
<div id=bar>
 <button id=bb title="back">&#8592;</button>
 <button id=rr title="reload">&#10227;</button>
 <button id=hh title="home">&#8962;</button>
 <input id=goto placeholder="https://&#8230;" autocomplete=off>
 <button id=go>go</button>
 <button id=mode title="tap/scroll vs drag">&#128070;</button>
 <button id=ky>&#9000;</button>
</div>
<div id=stage><img id=screen alt=""></div>
<div id=status>connecting&hellip;</div>
<div id=kb></div>
<script>__JS__</script></body></html>"""


# ---------------------------------------------------------------- routes

@bp.route("/phone-browser")
async def phone_browser_page():
    if not session.get("logged_in"):
        from app import _login_redirect
        # _login_redirect is a SYNC function (app.py) — do not await it:
        # awaiting the Response it returns raises TypeError -> 500
        return _login_redirect()
    html = await render_template_string(PAGE_HTML.replace("__JS__", PAGE_JS))
    return Response(html, mimetype="text/html")


@bp.websocket("/ws/phone-browser")
async def ws_phone_browser():
    """Bridge the phone's websocket to the shared BrowserSession.

    Frames and status flow session -> phone through one writer
    (frame_sender); the phone's input is checked against the session's
    serial control lock and forwarded to its input queue.  This client
    acquires control lazily on its first input, so another client (say,
    an app agent) can own the browser while the phone keeps watching;
    while the phone is locked out its status line shows the controller.
    """
    if not session.get("logged_in"):
        await websocket.close(code=1008, reason="unauthorized")
        return

    s = get_session()
    viewer = websocket._get_current_object()
    q = s.observe("phone")          # starts the session supervisor if needed
    owner = "phone-" + uuid.uuid4().hex[:8]
    in_q: asyncio.Queue = asyncio.Queue()
    log.info("pb viewer attached: %s (control: %s)",
             owner, s.controller or "none")
    try:
        async def viewer_reader():
            """The only task calling viewer.receive(); hands the phone's
            messages to in_q."""
            while True:
                data = await viewer.receive()
                if data is None:
                    log.info("pb viewer %s: disconnected", owner)
                    break  # phone went away
                if isinstance(data, (bytes, bytearray)):
                    continue
                try:
                    await in_q.put(json.loads(data))
                except Exception:
                    pass  # bad message from the phone; keep the session

        async def frame_sender():
            """The ONLY task calling viewer.send() for this connection.

            Quart's websocket is not safe for concurrent writers: the
            keepalive pings and binary frames used to race and corrupted
            the stream on the phone.  Everything (frames, pings, status
            messages) is therefore funnelled through q and written here,
            in order.
            """
            ns = 0
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=5)
                except asyncio.TimeoutError:
                    item = ("t", json.dumps({"t": "ping"}))  # belt & braces
                kind = item[0]
                if kind == "f":
                    _, num, jpeg = item
                    ns += 1
                    if ns <= 10:
                        log.info("pb viewer %s: frame %d to phone (%db)",
                                 owner, ns, len(jpeg))
                    payload = b"\x01" + num.to_bytes(4, "big") + jpeg
                else:
                    # status is a JSON *string*: send it as a text frame.
                    # Encoded to bytes it would arrive as binary and the
                    # phone's frame parser would drop it (u8[0] != 1),
                    # leaving the status stuck on "connecting to chrome…".
                    payload = item[1]
                try:
                    await asyncio.wait_for(viewer.send(payload), timeout=5)
                except asyncio.TimeoutError:
                    log.warning("pb viewer %s: send timed out; ending", owner)
                    break
                except Exception as ex:
                    log.warning("pb viewer %s: send error: %r; ending", owner, ex)
                    break

        async def input_dispatcher():
            """Phone input -> the shared session's serial input queue."""
            while True:
                m = await in_q.get()
                if m.get("t") == "ping":
                    continue  # keepalive from the phone UI
                log.info("pb input: %s", json.dumps(m)[:120])
                if s.controller is not None and s.controller != owner:
                    # serial control: another client owns the input queue
                    # right now; the phone can keep watching but not tap
                    q.put_nowait(("t", json.dumps(
                        {"t": "busy", "who": s.controller})))
                    continue
                if not s.acquire_control(owner):
                    q.put_nowait(("t", json.dumps(
                        {"t": "busy", "who": s.controller})))
                    continue
                # the session broadcast the new lock to everyone, including
                # this phone's own queue; restore this phone's status line
                # (it holds the lock, it is not locked out)
                q.put_nowait(("t", json.dumps({"t": "busy", "who": None})))
                s.send(m, owner)

        async def keepalive():
            """Nginx (and phone networks) kill idle websockets after a
            few seconds; a static page produces no frames, so ping every
            3s.  The ping is QUEUED for the single writer — never sent
            directly (that is what corrupted the stream before)."""
            n = 0
            while True:
                await asyncio.sleep(3)
                if q.qsize() > 32:
                    continue  # phone is lagging; don't pile on
                q.put_nowait(("t", json.dumps({"t": "ping"})))
                # belt & braces: resurrect the session supervisor if it
                # ever exits (e.g. an unexpected exception) while this
                # phone is still attached
                n += 1
                if n % 10 == 0:
                    s.ensure_started()

        tasks = [asyncio.create_task(c(), name=n) for c, n in
                 ((viewer_reader, "pb-vread"), (frame_sender, "pb-vsnd"),
                  (input_dispatcher, "pb-vid"), (keepalive, "pb-keep"))]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception() if not t.cancelled() else None
            log.info("pb viewer %s: ended; task=%s exc=%r",
                     owner, t.get_name(), exc)
            # surface a handler-side crash to the phone so its UI can retry
            if exc is not None and not isinstance(exc, asyncio.CancelledError):
                raise exc
    finally:
        s.unobserve(q)
        s.release_control(owner)
        log.info("pb viewer %s: released", owner)
