#!/usr/bin/env python3
"""Phase 0 spike: measure the rectangle Chrome's tab-capture pipeline returns.

Raw CDP (no Playwright) so no Emulation override masks the real raster scale:
the page's devicePixelRatio must be the scale produced by
--force-device-scale-factor, which is what the product ships.

Findings this harness produces (see PHASE0_RESULTS.md):
  * the captured track is the BROWSER WINDOW surface, not the emulated layout
    viewport -- so a phone viewport leaves a real gutter in the frame;
  * the track is rasterised at --force-device-scale-factor;
  * preferCurrentTab does not settle in Chrome for Testing 159, the
    --auto-select-tab-capture-source-by-title switch does.

    xvfb-run -a python3 phase0_probe_cdp.py --json out.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aiohttp

CHROME = os.environ.get("PROBE_CHROME", "/usr/local/bin/google-chrome")
SENTINEL = "__fixi_probe_target__"

CONTENT_HTML = """<!doctype html><html><head><meta charset="utf-8">
<title>PROBE_CONTENT</title>
<style>
  html,body{margin:0;padding:0;height:100%;background:#101010;color:#eee;
            font:14px/1.4 monospace;overflow:hidden}
  #left{position:fixed;left:0;top:0;width:20px;height:100%;background:#FF0000}
  #right{position:fixed;right:0;top:0;width:20px;height:100%;background:#00FF00}
  #top{position:fixed;left:0;top:0;width:100%;height:20px;background:#0000FF}
  #bottom{position:fixed;left:0;bottom:0;width:100%;height:20px;background:#FFFF00}
</style></head><body>
<div id="left"></div><div id="right"></div><div id="top"></div><div id="bottom"></div>
<script>
window.__probeInfo = () => ({
  innerWidth: window.innerWidth, innerHeight: window.innerHeight,
  dpr: window.devicePixelRatio, outerWidth: window.outerWidth,
  outerHeight: window.outerHeight, screen: {w: screen.width, h: screen.height},
  title: document.title
});
</script></body></html>"""

CONTROLLER_HTML = """<!doctype html><html><head><meta charset="utf-8">
<title>PROBE_CONTROLLER</title><body style="background:#222"></body></html>"""

# Real title assignment (a getter override does NOT update the tab title the
# --auto-select-tab-capture-source-by-title switch matches against).
SET_TITLE = ("(() => { document.title = '%s'; return document.title; })()")

CAPTURE_JS = """(() => {
  window.__probeResult = null;
  window.__probeState = 'calling';
  (async () => {
    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
        window.__probeState = 'unsupported';
        window.__probeResult = {ok:false,
          error: 'getDisplayMedia unavailable (mediaDevices=' +
                 (navigator.mediaDevices ? 'present' : 'undefined') + ')'};
        return;
      }
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: __VIDEO_CONSTRAINT__, audio: false});
      window.__probeState = 'resolved';
      const track = stream.getVideoTracks()[0];
      const st = track.getSettings ? track.getSettings() : {};
      window.__probeStream = stream;
      window.__probeResult = {ok:true,
        settings: {width: st.width, height: st.height, frameRate: st.frameRate,
                   displaySurface: st.displaySurface},
        readyState: track.readyState};
    } catch (e) {
      window.__probeState = 'rejected';
      window.__probeResult = {ok:false,
        error: (e && (e.name + ': ' + e.message)) || String(e)};
    }
  })();
  return 'started';
})()"""

POLL_JS = "(() => window.__probeResult)()"
STATE_JS = "(() => window.__probeState)()"

FRAME_JS = """(async () => {
  const stream = window.__probeStream;
  if (!stream) return {error: 'no stream'};
  const v = document.createElement('video');
  v.srcObject = stream; v.muted = true; v.playsInline = true;
  await new Promise(r => { v.onloadeddata = r; setTimeout(r, 8000); });
  const w = v.videoWidth, h = v.videoHeight;
  if (!w || !h) return {error: 'no video dims', w, h};
  const c = document.createElement('canvas');
  c.width = w; c.height = h;
  const g = c.getContext('2d', {willReadFrequently: true});
  g.drawImage(v, 0, 0);
  const d = g.getImageData(0, 0, w, h).data;
  const at = (x, y) => { const i = (y * w + x) * 4; return [d[i], d[i+1], d[i+2]]; };
  let rightEdge = -1, leftEdge = -1, topEdge = -1, bottomEdge = -1;
  const midY = Math.floor(h / 2);
  for (let x = w - 1; x >= 0; x--) { const p = at(x, midY);
    if (p[1] > 170 && p[0] < 100 && p[2] < 100) { rightEdge = x; break; } }
  for (let x = 0; x < w; x++) { const p = at(x, midY);
    if (p[0] > 170 && p[1] < 100 && p[2] < 100) { leftEdge = x; break; } }
  const midX = Math.floor(w / 2);
  for (let y = 0; y < h; y++) { const p = at(midX, y);
    if (p[2] > 170 && p[0] < 100 && p[1] < 100) { topEdge = y; break; } }
  for (let y = h - 1; y >= 0; y--) { const p = at(midX, y);
    if (p[0] > 170 && p[1] > 170 && p[2] < 100) { bottomEdge = y; break; } }
  return {w, h, rightEdge, leftEdge, topEdge, bottomEdge};
})()"""

MOTION_JS = """(async () => {
  const stream = window.__probeStream; if (!stream) return null;
  const v = document.createElement('video');
  v.srcObject = stream; v.muted = true; v.playsInline = true;
  await new Promise(r => { v.onloadeddata = r; setTimeout(r, 8000); });
  const c = document.createElement('canvas'); c.width = 64; c.height = 64;
  const g = c.getContext('2d', {willReadFrequently: true});
  const hash = () => { g.drawImage(v, 0, 0, 64, 64);
    const d = g.getImageData(0,0,64,64).data; let h = 0;
    for (let i=0;i<d.length;i+=4) h = (h*31 + d[i] + d[i+1]*3 + d[i+2]*7) >>> 0;
    return h; };
  const first = hash(); await new Promise(r => setTimeout(r, 1500));
  const second = hash();
  return {changed: first !== second, first, second};
})()"""


class CDP:
    """Minimal flat-session CDP client over the browser websocket."""

    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.pending = {}

    async def send(self, method, params=None, session_id=None, timeout=25):
        self.next_id += 1
        mid = self.next_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        fut = asyncio.get_event_loop().create_future()
        self.pending[mid] = fut
        await self.ws.send_json(msg)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.pending.pop(mid, None)
            raise

    def dispatch(self, msg):
        mid = msg.get("id")
        if mid is not None and mid in self.pending:
            fut = self.pending.pop(mid)
            if "error" in msg:
                fut.set_exception(RuntimeError(f"{msg['error']}"))
            else:
                fut.set_result(msg.get("result", {}))
        elif "method" in msg:
            pass

    async def eval(self, expression, session_id, user_gesture=False, timeout=25):
        res = await self.send("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True,
            "userGesture": user_gesture, "returnByValue": True},
            session_id=session_id, timeout=timeout)
        if res.get("exceptionDetails"):
            return {"ok": False,
                    "error": json.dumps(res["exceptionDetails"])[:300]}
        return res.get("result", {}).get("value")


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = (CONTENT_HTML if self.path.startswith("/content")
                else CONTROLLER_HTML).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _serve():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


async def _launch_chrome(args):
    profile = tempfile.mkdtemp(prefix="probe-chrome-")
    cmd = [CHROME, "--remote-debugging-port=0", f"--user-data-dir={profile}",
           "--no-first-run", "--no-default-browser-check", "--no-sandbox",
           "--disable-dev-shm-usage", "--hide-scrollbars", "--disable-gpu",
           "--enable-unsafe-swiftshader", "--allow-http-screen-capture",
           "--enable-usermedia-screen-capturing", "--auto-accept-this-tab-capture",
           f"--auto-select-tab-capture-source-by-title={SENTINEL}"] + args
    log_path = os.path.join(tempfile.gettempdir(),
                            f"probe-chrome-{int(time.time()*1000)}.log")
    log_fh = open(log_path, "wb")
    proc = subprocess.Popen(cmd, stdout=log_fh, stderr=log_fh)
    ws_url = None
    deadline = time.time() + 25
    while time.time() < deadline:
        with open(log_path, "rb") as fh:
            blob = fh.read().decode(errors="replace")
        for line in blob.splitlines():
            if "DevTools listening on" in line:
                ws_url = line.split("DevTools listening on")[-1].strip()
        if ws_url:
            break
        if proc.poll() is not None:
            raise RuntimeError(f"chrome exited; log={log_path}")
        time.sleep(0.2)
    if not ws_url:
        proc.kill()
        raise RuntimeError(f"no DevTools endpoint; log={log_path}")
    return proc, ws_url, profile, log_path


async def probe_case(port, window_size, dsf, method, layout, metrics_override):
    proc, ws_url, profile, log_path = await _launch_chrome([
        f"--window-size={window_size[0]},{window_size[1]}",
        f"--force-device-scale-factor={dsf}"])
    out = {"window": f"{window_size[0]}x{window_size[1]}", "dsf": dsf,
           "method": method, "layout": layout,
           "metrics_override": metrics_override}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(ws_url, max_msg_size=0) as ws:
                cdp = CDP(ws)

                async def pump():
                    async for wm in ws:
                        cdp.dispatch(wm.json() if hasattr(wm, "json") else wm)

                pump_task = asyncio.create_task(pump())

                async def new_tab(url, new_window=False):
                    params = {"url": url}
                    if new_window:
                        params["newWindow"] = True
                    t = await cdp.send("Target.createTarget", params)
                    sid = (await cdp.send("Target.attachToTarget",
                                          {"targetId": t["targetId"], "flatten": True})
                           )["sessionId"]
                    await cdp.send("Runtime.enable", {}, sid)
                    deadline = time.time() + 20
                    while time.time() < deadline:
                        st = await cdp.eval(
                            "(() => ({rs: document.readyState, h: location.href}))()", sid)
                        if (isinstance(st, dict) and st.get("rs") == "complete"
                                and str(st.get("h") or "").startswith(f"http://127.0.0.1:{port}")):
                            break
                        await asyncio.sleep(0.2)
                    return sid

                # TAB A = content, TAB B = controller/sender.
                if layout == "separate-window":
                    sid_a = await new_tab(f"http://127.0.0.1:{port}/content.html", new_window=True)
                    sid_b = await new_tab(f"http://127.0.0.1:{port}/controller.html")
                else:
                    sid_a = await new_tab(f"http://127.0.0.1:{port}/content.html")
                    sid_b = await new_tab(f"http://127.0.0.1:{port}/controller.html")

                if metrics_override:
                    await cdp.send("Emulation.setDeviceMetricsOverride",
                                   metrics_override, sid_a)

                # The content tab must carry the sentinel title for by-title.
                await cdp.eval(SET_TITLE % SENTINEL, sid_a)

                info = await cdp.eval("(() => window.__probeInfo())()", sid_a)
                out["viewport"] = info

                if method == "preferCurrentTab":
                    await cdp.send("Page.bringToFront", {}, sid_a)
                    await asyncio.sleep(0.4)
                    target_sid, constraint = sid_a, "{preferCurrentTab: true}"
                else:
                    await cdp.send("Page.bringToFront", {}, sid_b)
                    await asyncio.sleep(0.4)
                    target_sid, constraint = sid_b, "{}"

                # A real click gives the transient activation getDisplayMedia needs.
                for etype in ("mousePressed", "mouseReleased"):
                    await cdp.send("Input.dispatchMouseEvent", {
                        "type": etype, "x": 30, "y": 30, "button": "left",
                        "clickCount": 1}, target_sid)
                cap_js = CAPTURE_JS.replace("__VIDEO_CONSTRAINT__", constraint)
                await cdp.eval(cap_js, target_sid, user_gesture=True)

                cap = None
                for _ in range(24):
                    await asyncio.sleep(0.5)
                    cap = await cdp.eval(POLL_JS, target_sid)
                    if cap:
                        break
                    state = await cdp.eval(STATE_JS, target_sid)
                    if state in ("rejected", "unsupported"):
                        cap = await cdp.eval(POLL_JS, target_sid)
                        break
                out["capture"] = cap or {"ok": False,
                                         "error": "capture promise never settled"}
                out["capture_state"] = await cdp.eval(STATE_JS, target_sid)
                if not (cap or {}).get("ok"):
                    pump_task.cancel()
                    return out

                frame = await cdp.eval(FRAME_JS, target_sid)
                motion = await cdp.eval(MOTION_JS, target_sid)
                out["frame"] = frame
                out["motion_while_backgrounded"] = motion
                if isinstance(frame, dict) and frame.get("w"):
                    dpr = info.get("dpr") or 1
                    right = frame.get("rightEdge", -1)
                    left = max(0, frame.get("leftEdge", 0) or 0)
                    out["derived"] = {
                        "src_w": frame["w"], "src_h": frame["h"],
                        "css_w": info.get("innerWidth"), "css_h": info.get("innerHeight"),
                        "dpr": dpr,
                        "expected_out_w": int(round((info.get("innerWidth") or 0) * dpr)),
                        "expected_out_h": int(round((info.get("innerHeight") or 0) * dpr)),
                        "crop_x": left if frame.get("leftEdge", -1) >= 0 else None,
                        "crop_y": frame.get("topEdge") if frame.get("topEdge", -1) >= 0 else None,
                        "crop_w": (right + 1 - left) if right >= 0 else None,
                        "crop_h": (frame["h"] - frame["bottomEdge"])
                                  if frame.get("bottomEdge", -1) >= 0 else None,
                        "gutter_right_px": (frame["w"] - (right + 1)) if right >= 0 else None,
                    }
                pump_task.cancel()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="/workspace/audit/phase0_results.json")
    ap.add_argument("--only", default=None)
    args = ap.parse_args()

    srv, port = _serve()
    OV390 = {"width": 390, "height": 844, "deviceScaleFactor": 3, "mobile": True}
    CASES = [
        ((500, 844), 1, "by-title", "same-window", None),
        ((500, 844), 2, "by-title", "same-window", None),
        ((500, 844), 3, "by-title", "same-window", None),
        ((1280, 800), 1, "by-title", "same-window", None),
        ((1280, 800), 2, "by-title", "same-window", None),
        ((390, 844), 1, "by-title", "same-window", None),
        ((390, 844), 3, "by-title", "same-window", None),
        ((390, 844), 3, "by-title", "same-window", OV390),
        ((500, 844), 3, "by-title", "separate-window", None),
        ((390, 844), 3, "by-title", "separate-window", OV390),
        ((500, 844), 1, "preferCurrentTab", "same-window", None),
    ]

    results = []
    for win, dsf, method, layout, ov in CASES:
        label = f"{win[0]}x{win[1]} dsf{dsf} {method} {layout} ov={bool(ov)}"
        if args.only and args.only not in label:
            continue
        print(f"=== {label} ===", flush=True)
        try:
            r = await probe_case(port, win, dsf, method, layout, ov)
            results.append(r)
            print("  view:", json.dumps(r.get("viewport")), flush=True)
            print("  cap:", json.dumps((r.get("capture") or {}).get("settings")
                                       or (r.get("capture") or {}).get("error")), flush=True)
            print("  derived:", json.dumps(r.get("derived")), flush=True)
            print("  motion:", json.dumps(r.get("motion_while_backgrounded")), flush=True)
        except Exception as e:
            print("  FAILED:", type(e).__name__, e, flush=True)
            results.append({"window": label, "error": f"{type(e).__name__}: {e}"})
    srv.shutdown()
    with open(args.json, "w") as f:
        json.dump(results, f, indent=2, default=str)
    print("wrote", args.json)


if __name__ == "__main__":
    asyncio.run(main())
