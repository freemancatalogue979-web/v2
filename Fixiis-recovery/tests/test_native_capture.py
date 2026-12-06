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

print(f"native capture trial: {CHECKS} checks passed")
