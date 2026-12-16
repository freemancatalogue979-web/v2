#!/usr/bin/env python3
"""The visitor surface is the DOM mirror; there is no video lane.

What this pins:

  * the client-video modules do not exist any more;
  * neither the server nor the client speaks a video lane (no WebRTC
    signalling, no native capture, no super-sampled frame contract);
  * the visitor surface is the DOM mirror: the capture sends a full document
    and the client renders it;
  * the admin keeps its own CDP screencast relay and PCM keeps its own, so
    the operator's live view is untouched by the strip.

Run: PYTHONPATH=. python tests/test_no_video_lane.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHECKS = 0


def ok(cond, label):
    global CHECKS
    assert cond, label
    CHECKS += 1


def reader(name):
    return (ROOT / name).read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 1. The video modules are gone
# ---------------------------------------------------------------------------
for gone in ("webrtc_stream.py", "video_encoder.py", "frame_pool.py",
             "native_capture.py", "aioice_patch.py"):
    ok(not (ROOT / gone).exists(), "%s is gone" % gone)

# ---------------------------------------------------------------------------
# 2. No video lane survives in the code that is left
#
# browser_manager.py is not checked for RTCPeerConnection on purpose: the
# stealth script wraps the PAGE's own WebRTC so it cannot leak the host IP.
# That is privacy hardening for the captured site, not a streaming lane.
# ---------------------------------------------------------------------------
core = reader("session.py") + reader("api.py") + reader("config.py")
for needle in ("webrtc_stream", "native_capture", "stream_meta", "frame_map",
               "stream_renderer", "supersample_scale", "aiortc",
               "RTCPeerConnection", "webrtc_offer", "webrtc_ready"):
    ok(needle not in core, "the server does not mention %s" % needle)

launchers = reader("browser_manager.py") + reader("sb_backend.py")
for needle in ("webrtc_stream", "native_capture", "stream_renderer",
               "supersample_scale", "aiortc", "webrtc_offer", "webrtc_ready",
               "stream_meta", "frame_map"):
    ok(needle not in launchers, "the browser launch does not mention %s" % needle)

client = reader("client.html")
for needle in ("webrtc", "WebRTC", "RTCPeerConnection", "parseSscf", "renderSscf",
               "native_capture", "streamActive", "streamScale", "<video"):
    ok(needle not in client, "the client does not mention %s" % needle)

# ---------------------------------------------------------------------------
# 3. The visitor surface is the DOM mirror
# ---------------------------------------------------------------------------
session = reader("session.py")
capture = reader("dom_capture.py")
ok("DOMCaptureSession" in session, "the session binds the DOM capture")
ok("capture_remote_page" in session, "and ships the page to the client")
ok('"type": "full_document"' in capture, "the capture sends a full document")
ok("'full_document'" in client, "the client renders a full document")
ok("'dom_patch'" in client, "and applies the deltas")
ok('"type":"dom_patch"' in capture, "the capture sends the deltas too")

# ---------------------------------------------------------------------------
# 4. The admin's own screencast is untouched
# ---------------------------------------------------------------------------
api = reader("api.py")
ok("_admin_screencast_start" in api, "the admin keeps its CDP screencast relay")
ok("Page.startScreencast" in api, "it is a real CDP screencast")
ok("from config import stream_dpr" in api, "and it still renders at the shared scale")
pcm = reader("pcm_manager.py")
ok("Page.startScreencast" in pcm, "PCM keeps its own screencast too")

# ---------------------------------------------------------------------------
# 5. The shared scale helpers survive (the admin path needs them)
# ---------------------------------------------------------------------------
cfg = reader("config.py")
for kept in ("def stream_dpr(", "def frame_to_css(", "def clamp_dpr("):
    ok(kept in cfg, "config.py still has %s" % kept)

# ---------------------------------------------------------------------------
# 6. The video dependencies are gone from the install list
# ---------------------------------------------------------------------------
req = reader("requirements.txt").lower()
for gone in ("aiortc", "opencv", "numpy", "pillow"):
    ok(gone not in req, "requirements.txt has no %s" % gone)

print("no video lane: %d checks passed" % CHECKS)
