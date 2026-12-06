#!/usr/bin/env python3
"""Client CSS-pixel viewport + client-DPR browser sizing.

The browser must open and resize like the user's real browser: innerWidth /
innerHeight stay in CSS pixels and devicePixelRatio is the client's own. It
must not turn a DPR-1 client into a 2x/3x surface, force a phone preset's
viewport, or keep the launch scale after a resize.

Run: PYTHONPATH=. python tests/test_client_css_dpr.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHECKS = 0


def ok(cond, label):
    global CHECKS
    assert cond, label
    CHECKS += 1


from config import supersample_scale  # noqa: E402
from session import NeoStreamingSession  # noqa: E402
from webrtc_stream import WebRTCConfig, WebRTCStreamer  # noqa: E402


# 1. The client's DPR, not a server-side super-sample guess. -----------------
ok(supersample_scale(pixel_ratio=1, is_mobile=False, css_width=1920, css_height=1080) == 1,
   "a 1x desktop launches at 1x instead of a forced 2x surface")
ok(supersample_scale(pixel_ratio=1, is_mobile=True, css_width=390, css_height=844) == 1,
   "a 1x phone is not forced to 3x")
ok(supersample_scale(pixel_ratio=2, is_mobile=True, css_width=390, css_height=844) == 2,
   "a 2x phone launches at its own 2x")
ok(supersample_scale(pixel_ratio=1.25, is_mobile=False, css_width=1536, css_height=864) == 1.25,
   "fractional Windows display scaling is preserved")
ok(supersample_scale(pixel_ratio=1.5, is_mobile=False, css_width=1536, css_height=864) == 1.5,
   "150% Windows scaling is preserved")
ok(supersample_scale(pixel_ratio=3, is_mobile=False, css_width=3840, css_height=2160) == 1,
   "an oversized surface is still bounded safely")

# 2. Launch/resize paths pass the raw DPR and CSS viewport. ------------------
bm = (ROOT / "browser_manager.py").read_text(encoding="utf-8", errors="replace")
ok("viewport_width = mobile_viewport_width" not in bm,
   "simple launch cannot swap the client CSS viewport for a device preset")
ok(bm.count("device_scale_factor = float(_supersample_scale(") >= 3,
   "direct, Playwright, and simple launch all use the client DPR")
ok("max(1, int(round(device_scale_factor)))" not in bm,
   "launch does not round 1.25/1.5 DPR to an integer")
ok('"--force-device-scale-factor=" + ("%g" % float(device_scale_factor))' in bm,
   "the Chrome compositor flag preserves fractional DPR")
ok("if abs(float(device_scale_factor) - 1.0)" not in bm,
   "a 1x client is explicitly forced so a scaled Windows host cannot leak its DPR")
sb = (ROOT / "sb_backend.py").read_text(encoding="utf-8", errors="replace")
ok('"--force-device-scale-factor=" + ("%g" % _scale)' in sb,
   "the SB/UC launch path also forces the exact client DPR")
ok("_outer_h += int(_chrome_h)" in sb,
   "the SB outer window leaves room for browser chrome around the CSS viewport")

session_src = (ROOT / "session.py").read_text(encoding="utf-8", errors="replace")
sb_launch = session_src.split("launch_for_session(", 1)[1].split("self.user_id", 1)[0]
ok("float(self.pixel_ratio)" in sb_launch,
   "SB launch receives the raw client DPR, not a derived super-sample scale")
pw_launch = session_src.split("self.browser_manager.create_browser(", 1)[1].split("self.user_id", 1)[0]
ok("float(self.pixel_ratio)" in pw_launch,
   "Playwright launch receives the raw client DPR")

# 3. handle_resize recalculates the client DPR and CSS layout. ---------------
class _Page:
    def __init__(self):
        self.sizes = []

    def is_closed(self):
        return False

    async def set_viewport_size(self, size):
        self.sizes.append(dict(size))


s = NeoStreamingSession.__new__(NeoStreamingSession)
s.viewport = {"width": 1280, "height": 720, "pixelRatio": 1.0}
s.pixel_ratio = 1.0
s.is_mobile = False
s.supersample_scale = 1.0
s.pages = {"p": _Page()}
s.active_page_id = "p"
s.page = s.pages["p"]
s.context = None
s._streamer = None


async def _noop(*_a, **_kw):
    return None


s._send_stream_meta = _noop
s._log_browser_geometry = _noop
asyncio.run(s.handle_resize({"width": 1536, "height": 864, "pixelRatio": 1.25}))
ok(s.viewport["width"] == 1536 and s.viewport["height"] == 864,
   "resize stores CSS dimensions, not physical device pixels")
ok(s.pixel_ratio == 1.25, "resize stores the client DPR")
ok(s.supersample_scale == 1.25, "resize recomputes the surface scale")
_last = s.pages["p"].sizes[-1]
ok((_last["width"], _last["height"], _last["deviceScaleFactor"]) == (1536, 864, 1.25),
   "Chrome receives CSS width/height plus the client DPR")

# 4. Stream metadata and WebRTC capture use the same fractional scale. --------
s.supersample_scale = 1.25
s.session_id = "css-dpr-test"
meta = s._stream_meta_payload()
ok(meta["css_width"] == 1536 and meta["css_height"] == 864,
   "metadata keeps the CSS viewport logical")
ok(meta["scale"] == 1.25, "metadata carries the exact client DPR")
ok(meta["frame_width"] == 1920 and meta["frame_height"] == 1080,
   "metadata physical dimensions are CSS x DPR")

streamer = WebRTCStreamer(WebRTCConfig(
    css_width=1536, css_height=864, scale=1.25,
    capture_width=1920, capture_height=1080,
))
asyncio.run(streamer.update_viewport(1280, 720, scale=1.25))
ok(streamer.config.scale == 1.25, "live WebRTC resize keeps fractional DPR")
ok((streamer.config.capture_width, streamer.config.capture_height) == (1600, 900),
   "live WebRTC capture dimensions are CSS x DPR")
fps_session = NeoStreamingSession.__new__(NeoStreamingSession)
fps_session.config = type("Cfg", (), {"target_fps": 60})()
fps_session._fps_min = 24
fps_session._fps_max = 60
fps_session.is_mobile = False
ok(fps_session._initial_stream_fps(1920, 1080) == 45,
   "a 1x 1080p Windows surface starts at a sustainable 45 fps")
ok(fps_session._initial_stream_fps(1280, 720) == 60,
   "small surfaces can still use 60 fps")

em = WebRTCStreamer(WebRTCConfig(css_width=390, css_height=844, scale=2.0))
class _CDP:
    def __init__(self):
        self.calls = []

    async def send(self, method, params=None):
        self.calls.append((method, params or {}))
        return {}

cdp = _CDP()
em._cdp_client = cdp
asyncio.run(em._apply_cdp_emulation())
metrics = next(p for m, p in cdp.calls if m == "Emulation.setDeviceMetricsOverride")
ok((metrics["width"], metrics["height"], metrics["deviceScaleFactor"]) == (390, 844, 2.0),
   "CDP emulation separates CSS layout and device DPR")

print(f"client CSS/DPR sizing: {CHECKS} checks passed")
