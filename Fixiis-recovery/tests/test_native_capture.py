#!/usr/bin/env python3
"""Isolated Chrome-native capture/direct-WebRTC trial invariants.

Run: PYTHONPATH=. python tests/test_native_capture.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHECKS = 0


def ok(cond, label):
    global CHECKS
    assert cond, label
    CHECKS += 1


def source(name):
    return (ROOT / name).read_text(encoding="utf-8", errors="replace")


# 1. Launch switches ---------------------------------------------------------
os.environ["NATIVE_CAPTURE"] = "1"
from native_capture import (  # noqa: E402
    NATIVE_CAPTURE_TARGET_TITLE,
    NativeCaptureBridge,
    native_capture_chrome_args,
    native_capture_enabled,
    new_native_capture_token,
)

ok(native_capture_enabled(), "native capture defaults on when NATIVE_CAPTURE=1")
args = native_capture_chrome_args()
ok(any(a.startswith("--auto-select-tab-capture-source-by-title=") for a in args),
   "Chrome gets automatic tab-source selection")
ok(NATIVE_CAPTURE_TARGET_TITLE in " ".join(args),
   "auto-select matches the private sentinel title")
ok("--allow-http-screen-capture" in args,
   "the LAN HTTP controller can call getDisplayMedia")
ok("--enable-usermedia-screen-capturing" in args,
   "Chrome enables its screen-capture user-media path")
os.environ["NATIVE_CAPTURE"] = "0"
ok(not native_capture_enabled(), "NATIVE_CAPTURE=0 disables the trial")
ok(native_capture_chrome_args() == [], "disabled trial adds no Chrome switches")
os.environ["NATIVE_CAPTURE"] = "1"

bm = source("browser_manager.py")
sb = source("sb_backend.py")
ok("native_capture_chrome_args" in bm, "Playwright/direct launches get native switches")
ok("native_capture_chrome_args" in sb, "SeleniumBase launches get native switches")

# 2. Signaling bridge --------------------------------------------------------
class WS:
    def __init__(self):
        self.sent = []
    async def send_json(self, payload):
        self.sent.append(payload)

async def bridge_checks():
    bridge = NativeCaptureBridge("s1", new_native_capture_token())
    controller, viewer = WS(), WS()
    await bridge.attach_controller(controller)
    await bridge.attach_viewer(viewer)
    await bridge.send_controller({"type": "offer", "sdp": "x"})
    await bridge.send_viewer({"type": "native_capture_stats", "stats": {"fps": 60}})
    ok(controller.sent[-1]["type"] == "offer", "controller receives SDP")
    ok(viewer.sent[-1]["type"] == "native_capture_stats", "viewer receives stats")
    await bridge.detach_controller(controller)
    ok(not bridge.controller_ready.is_set(), "controller disconnect clears readiness")
    await bridge.detach_viewer(viewer)
    ok(bridge.viewer_ws is None, "viewer disconnect clears only the viewer")

asyncio.run(bridge_checks())

# 2b. CDP Runtime.evaluate result unwrapping -------------------------------
from native_capture import decode_cdp_evaluate_value  # noqa: E402
ok(decode_cdp_evaluate_value({"result": {"type": "object", "value": {"ok": True}}}) == {"ok": True},
   "Playwright/SB Runtime.evaluate RemoteObject is unwrapped")
ok(decode_cdp_evaluate_value({"result": {"result": {"type": "object", "value": {"ok": True}}}}) == {"ok": True},
   "raw protocol envelope is unwrapped")
ok(decode_cdp_evaluate_value({"result": {"type": "string", "value": "ready"}}) == "ready",
   "primitive return values survive")
ok(decode_cdp_evaluate_value({"result": {}, "exceptionDetails": {"text": "boom"}}) == {"ok": False, "error": "boom"},
   "CDP exceptions become a clear error")

# 3. Session integration -----------------------------------------------------
from session import NeoStreamingSession  # noqa: E402
session_src = source("session.py")
for name in (
    "stop_server_video_pipeline",
    "start_native_capture",
    "handle_native_webrtc_offer",
    "handle_native_webrtc_ice",
    "stop_native_capture",
):
    ok(hasattr(NeoStreamingSession, name), f"session exposes {name}")
ok("_native_controller_opening" in session_src,
   "controller tab is excluded from content-tab switching")
ok("stop_server_video_pipeline" in session_src,
   "native trial stops aiortc/OpenCV before measuring Chrome")
ok("userGesture" in session_src,
   "getDisplayMedia is invoked with CDP user-gesture semantics")

# 4. Controller / viewer browser code ---------------------------------------
controller = source("native_capture_controller.html")
test = source("native_capture_test.html")
ok("navigator.mediaDevices.getDisplayMedia" in controller,
   "controller captures through getDisplayMedia")
ok("displaySurface: 'browser'" in controller and "selfBrowserSurface: 'include'" in controller,
   "controller requests tab capture including the controller itself")
ok("new RTCPeerConnection" in controller, "controller owns the WebRTC sender")
ok("pc.addTrack(track, stream)" in controller, "captured MediaStreamTrack goes directly to WebRTC")
ok("scaleResolutionDownBy = 1" in controller, "native capture is not downscaled")
ok("degradationPreference" in controller and "maxFramerate" in controller,
   "native encoder is configured for full-rate detail")
ok("encoderImplementation" in controller and "qualityLimitationReason" in controller,
   "controller reports Chrome encoder internals")
ok("native_capture_start" in test, "test viewer requests the native lane")
ok("native_webrtc_offer" in test and "native_webrtc_answer" in test,
   "test viewer performs direct WebRTC signaling")
ok("requestVideoFrameCallback" in test, "test viewer measures presented-frame pacing")
ok("mousePayload('mousemove'" in test and "subtype: 'keydown'" in test,
   "test viewer can measure input latency")

api = source("api.py")
ok('@app.get("/native-capture")' in api and '@app.get("/native-capture/controller")' in api,
   "both isolated trial pages are served")
ok('@app.websocket("/ws/native-capture")' in api,
   "controller has its own authenticated signaling socket")
ok("native_capture_start" in api and "native_webrtc_ice_candidate" in api,
   "main /ws routes native control without displacing existing WebRTC")
ok("hmac.compare_digest" in api, "controller token is checked")

# 5. Production client integration -----------------------------------------
client = source("client.html")
for needle, label in (
    ("native_capture_start", "client.html requests the native lane"),
    ("native_webrtc_offer", "client.html creates the direct SDP offer"),
    ("native_webrtc_answer", "client.html consumes the controller answer"),
    ("native_webrtc_ice_candidate", "client.html trickles ICE to the controller"),
    ("native_capture_available", "client.html uses the server capability advert"),
    ("fallbackToServerWebRTC", "client.html has a native failure fallback"),
    ("type: 'native_capture_stop'", "fallback stops the orphaned native lane"),
    ("window.__FIXI_STREAM_STATS__", "client.html exposes presented-frame diagnostics"),
):
    ok(needle in client, label)

ok("native_capture_available" in api,
   "session_info advertises native capture to the production client")
ok("captureWidth" in client and "captureHeight" in client,
   "client asks for the real CSS x DPR capture surface")
ok("videoConstraints.width = {ideal: captureWidth}" in controller
   and "videoConstraints.height = {ideal: captureHeight}" in controller,
   "controller requests full-size capture without capping live resize")
ok("native_options[\"captureWidth\"]" in session_src,
   "resize updates the physical surface used by native re-acquire")

# 6. Reconnect reuse and stale-start safety --------------------------------
session_src = source("session.py")
ok("viewer_generation" in session_src and "expected_bridge" in session_src,
   "native starts are fenced against stale sockets/restarts")
ok("capture_target_id" in session_src,
   "native reconnect reuses only the track for the active content tab")

class _Target:
    pass

class _LiveControllerPage:
    def is_closed(self):
        return False

class _Bridge:
    def __init__(self, target_id="target-1"):
        self.capturing = True
        self.controller_ready = asyncio.Event()
        self.controller_ready.set()
        self.capture_target_id = target_id
        self.last_stats = {"width": 1170, "height": 2532, "frameRate": 60}
        self.last_options = {}
        self.ice_servers = [{"urls": "stun:test"}]
        self.attached = []
        self.controller_messages = []
        self.last_error = ""
        self.started_at = None

    async def attach_viewer(self, ws):
        self.attached.append(ws)

    async def send_controller(self, payload):
        self.controller_messages.append(payload)

    def status(self):
        return {"capturing": self.capturing}


def _native_session(bridge, *, current=True):
    s = NeoStreamingSession.__new__(NeoStreamingSession)
    s.session_id = "native-reuse-test"
    s.is_active = True
    s._native_start_lock = asyncio.Lock()
    s._native_bridge = bridge
    s._native_controller_page = _LiveControllerPage()
    s._native_controller_opening = False
    s._native_generation = 0
    s._native_stop_task = None
    target = _Target()
    s.get_active_page = lambda: target
    s._page_target_identity = lambda _target: "target-1"
    s.is_websocket_current = lambda _ws, _generation: current
    calls = []
    async def _stop():
        calls.append("stop")
    async def _resume():
        calls.append("resume")
    s.stop_server_video_pipeline = _stop
    s.resume_server_video_pipeline = _resume
    return s, target, calls


async def _reuse_checks():
    bridge = _Bridge()
    s, _target, calls = _native_session(bridge)
    viewer = object()
    result = await s.start_native_capture(
        viewer_ws=viewer, options={}, viewer_generation=1
    )
    ok(result["capture"]["width"] == 1170, "reconnect reuses the live Chrome track")
    ok(bridge.attached == [viewer], "reconnect attaches the new viewer socket")
    ok(calls == ["stop"], "reuse does not restart the server encoder")

    stale = _Bridge()
    s2, _target2, calls2 = _native_session(stale, current=False)
    raised = False
    try:
        await s2.start_native_capture(
            viewer_ws=object(), options={}, viewer_generation=1
        )
    except RuntimeError as exc:
        raised = "no longer current" in str(exc)
    ok(raised, "a stale socket cannot take over native capture")
    ok(calls2 == [], "stale start is rejected before touching the server pipeline")

    other = _Bridge()
    s3, _target3, calls3 = _native_session(_Bridge())
    raised = False
    try:
        await s3.start_native_capture(
            viewer_ws=None, options={}, expected_bridge=other
        )
    except RuntimeError as exc:
        raised = "stopped" in str(exc)
    ok(raised, "a cancelled restart cannot create/reacquire a new lane")
    ok(calls3 == [], "stale restart is rejected before stopping the fallback")

    # A start queued behind a native_capture_stop must not re-open capture.
    s4, _target4, calls4 = _native_session(_Bridge())
    s4._native_generation = 7
    raised = False
    try:
        await s4.start_native_capture(
            viewer_ws=None, options={}, expected_native_generation=6
        )
    except RuntimeError as exc:
        raised = "superseded" in str(exc)
    ok(raised, "a start queued before stop is fenced by the native generation")
    ok(calls4 == [], "stale queued start never touches the server pipeline")


asyncio.run(_reuse_checks())


class _CaptureTarget:
    async def title(self):
        return "content"

    async def evaluate(self, *_args):
        return True

    async def bring_to_front(self):
        return None


async def _failure_restores_server():
    bridge = _Bridge(target_id="old-target")
    s, _target, calls = _native_session(bridge)
    s.get_active_page = lambda: _CaptureTarget()
    s._native_controller_page = _LiveControllerPage()
    async def _deny(*_args, **_kwargs):
        return {"ok": False, "error": "capture denied"}
    s._evaluate_with_user_gesture = _deny
    raised = False
    try:
        await s.start_native_capture(viewer_ws=None, options={})
    except RuntimeError as exc:
        raised = "capture denied" in str(exc)
    ok(raised, "a Chrome capture failure is reported")
    ok(calls == ["stop", "resume"],
       "failed re-acquire stops the stale native track and restores server video")
    ok(bridge.capturing is False, "failed re-acquire clears stale capturing state")
    ok(any(m.get("type") == "stop" for m in bridge.controller_messages),
       "failed re-acquire tells the controller to release the old track")


asyncio.run(_failure_restores_server())


async def _stop_generation_checks():
    s, _target, _calls = _native_session(_Bridge())
    s._native_generation = 4
    await s.stop_native_capture(advance_generation=False)
    ok(s._native_generation == 4,
       "the API's reserved stop generation is not advanced twice")
    await s.stop_native_capture(advance_generation=True)
    ok(s._native_generation == 5,
       "direct stop callers still advance the generation themselves")


asyncio.run(_stop_generation_checks())

print(f"native capture production: {CHECKS} checks passed")
