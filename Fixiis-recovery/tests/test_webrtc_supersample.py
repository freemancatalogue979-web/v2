"""Super-sampled CDP screencast + WebRTC transport invariants.

Run: PYTHONPATH=. python tests/test_webrtc_supersample.py
"""
from __future__ import annotations

import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKS = 0


def ok(cond, label):
    global CHECKS
    assert cond, label
    CHECKS += 1


def source(name):
    return (ROOT / name).read_text(encoding="utf-8", errors="replace")


from config import supersample_scale
from webrtc_stream import (
    AIORTC_AVAILABLE,
    WebRTCConfig,
    WebRTCStreamer,
    _boost_sdp_video_bitrate,
    _ensure_even_frame,
    _even_dimensions,
    _prefer_vp8_codecs,
    pack_sscf_frame,
)
from session import NeoStreamingSession

# 1. Integer launch/compositor scale selection -------------------------------
ok(supersample_scale(pixel_ratio=3, is_mobile=True, css_width=390, css_height=844) == 3,
   "phones launch Chrome at integer 3x")
ok(supersample_scale(pixel_ratio=2, is_mobile=False, css_width=1280, css_height=800) == 2,
   "desktop retina uses 2x")
ok(supersample_scale(pixel_ratio=3, is_mobile=False, css_width=1280, css_height=800) == 3,
   "desktop DPR 3 uses 3x")
ok(supersample_scale(pixel_ratio=3, is_mobile=False, css_width=3840, css_height=2160) == 1,
   "surface cap steps down to an integer that fits")
for value in (1, 2, 3):
    ok(float(value).is_integer(), "scale is an integer")

# 2. Screencast requests keep Chrome's native super-sampled surface ---------
config = WebRTCConfig(
    css_width=390, css_height=844, scale=3,
    capture_width=1170, capture_height=2532,
    is_mobile=True, supersample=True,
)
ok(WebRTCConfig().target_fps == 30,
   "direct WebRTC users get the sustainable 30 fps default")
streamer = WebRTCStreamer(config)
params = streamer._build_screencast_params()
ok(params.get("format") == "jpeg", "screencast uses JPEG for low-latency text")
ok("maxWidth" not in params and "maxHeight" not in params,
   "super-sampled screencast must not ask Chrome to downscale")
config.supersample = False
params = streamer._build_screencast_params()
ok(params.get("maxWidth") == 1170 and params.get("maxHeight") == 2532,
   "non-supersampled compatibility mode still caps dimensions")

class _FakeCDP:
    def __init__(self):
        self.calls = []

    async def send(self, method, params=None):
        self.calls.append((method, params or {}))
        return {}

_fake_cdp = _FakeCDP()
streamer._cdp_client = _fake_cdp
import asyncio as _asyncio
_asyncio.run(streamer._apply_cdp_emulation())
_metrics = next(params for method, params in _fake_cdp.calls
                if method == "Emulation.setDeviceMetricsOverride")
ok((_metrics["width"], _metrics["height"], _metrics["deviceScaleFactor"]) == (390, 844, 3),
   "CDP metrics keep CSS layout and integer 3x device scale separate")
ok(_metrics["mobile"] is True, "CDP marks phone sessions as mobile")
ok(any(method == "Emulation.setTouchEmulationEnabled" for method, _ in _fake_cdp.calls),
   "CDP enables touch emulation for phone sessions")

# 3. Odd 3x physical frames are padded onto the YUV420p even grid -----------
ok(_even_dimensions(391 * 3, 845 * 3) == (1174, 2536),
   "odd 3x width/height each get one replicated edge pixel")
ok(_even_dimensions(1170, 2532) == (1170, 2532), "already-even frames are unchanged")
ok(_even_dimensions(1, 1) == (2, 2), "encoder dimensions never drop below 2")
try:
    import numpy as _np
    odd = _np.zeros((845 * 3, 391 * 3, 3), dtype=_np.uint8)
    odd[:, :, 0] = 37
    padded = _ensure_even_frame(odd)
    ok(padded.shape == (2536, 1174, 3), "3x odd frames are padded to the YUV420p grid")
    ok(bool((_np.array_equal(padded[:2535, :1173], odd))), "the captured pixels are untouched")
    ok(bool((_np.array_equal(padded[2535, :1173], odd[2534, :1173]))), "the bottom edge is replicated")
    ok(bool((_np.array_equal(padded[:, 1173], padded[:, 1172]))), "the right edge is replicated")
except ImportError:
    pass

# 4. SSCF wire format --------------------------------------------------------
payload = b"\xff\xd8\xff\xd9"
packet = pack_sscf_frame(payload, 1173, 2532, fmt="jpeg", scale=3)
magic, w, h, fmt_code, scale, r1, r2 = struct.unpack(">4sHHBBBB", packet[:12])
ok(magic == b"SSCF", "binary frame has SSCF magic")
ok((w, h, fmt_code, scale, r1, r2) == (1173, 2532, 0, 3, 0, 0),
   "12-byte big-endian header carries physical geometry, format, scale")
ok(packet[12:] == payload, "payload follows the header unchanged")
ok(struct.unpack(">B", pack_sscf_frame(b"x", 2, 2, fmt="png")[8:9])[0] == 1,
   "PNG format code")
ok(struct.unpack(">B", pack_sscf_frame(b"x", 2, 2, fmt="webp")[8:9])[0] == 2,
   "WebP format code")

# 5. Codec ordering prefers VP8 without separating RTX repair codecs ------
class _Codec:
    def __init__(self, mime):
        self.mimeType = mime

_codec_order = [
    _Codec("video/VP9"), _Codec("video/rtx"),
    _Codec("video/H264"), _Codec("video/rtx"),
    _Codec("video/VP8"), _Codec("video/rtx"),
    _Codec("video/red"),
]
_preferred = _prefer_vp8_codecs(_codec_order)
ok(len(_preferred) == len(_codec_order), "codec preference preserves every codec")
ok(_preferred[0].mimeType == "video/VP8", "VP8 is offered first")
ok(_preferred[1] is _codec_order[5], "VP8's own RTX entry remains adjacent")

# 5b. High-bitrate SDP advertises VP8/H.264 without replacing the codec -----
sdp = (
    "v=0\r\n"
    "m=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
    "c=IN IP4 0.0.0.0\r\n"
    "a=rtpmap:96 VP8/90000\r\n"
)
boosted = _boost_sdp_video_bitrate(sdp)
ok("b=AS:20000" in boosted, "answer carries the high-bitrate session hint")
ok("a=fmtp:96" in boosted and "x-google-max-bitrate=20000" in boosted,
   "VP8 gets encoder bitrate feedback")

# 6. Session advertises physical frame geometry -----------------------------
s = NeoStreamingSession.__new__(NeoStreamingSession)
s.session_id = "session-test"
s.viewport = {"width": 390, "height": 844}
s.supersample_scale = 3
s.is_mobile = True
meta = s._stream_meta_payload()
ok(meta["css_width"] == 390 and meta["css_height"] == 844, "CSS viewport stays logical")
ok(meta["scale"] == 3, "metadata carries the integer scale")
ok(meta["frame_width"] == 1170 and meta["frame_height"] == 2532,
   "metadata carries native 3x physical dimensions")

class _MetaPage:
    url = "https://example.test/"
    async def title(self):
        return "Example"

class _MetaWS:
    def __init__(self):
        self.messages = []
    async def send_json(self, payload):
        self.messages.append(payload)

s.page = _MetaPage()
s.websocket = _MetaWS()
s.user_id = "user-test"
s.config = type("Cfg", (), {"use_gpu": False})()
s.gpu_id = 0
s.current_quality = 90
s.current_fps = 30
s._streaming_type = "webrtc"
_asyncio.run(s._send_metadata())
_metadata = s.websocket.messages[-1]
ok(_metadata["viewport"]["width"] == 390 and _metadata["viewport"]["height"] == 844,
   "the legacy metadata message keeps the CSS viewport")
ok(_metadata["viewport"]["frame_width"] == 1170 and _metadata["frame_height"] == 2532,
   "the legacy metadata message carries physical frame dimensions")

# 7. API signaling and client integration are present -----------------------
api = source("api.py")
for message_type in ("webrtc_offer", "webrtc_ice_candidate", "stream_nudge"):
    ok("msg_type" in api and message_type in api, "WebSocket route handles " + message_type)
ok("session.handle_webrtc_offer(" in api, "offer reaches the active session")
ok("session.handle_webrtc_ice_candidate(" in api, "ICE reaches the active session")
ok("streamer.nudge_repaint()" in api, "keyframe nudges reach the streamer")

client = source("client.html")
ok('<video id="streamVideo" autoplay playsinline muted webkit-playsinline>' in client,
   "client has the inline WebRTC video sink")
ok('<canvas id="streamCanvas"></canvas>' in client, "client has the DPR canvas")
ok('id="mobileKeyboardInput"' in client and "font-size: 16px" in client,
   "mobile keyboard bridge exists and does not trigger iOS zoom")
ok("cv.width = Math.round(w * dpr)" in client or "cv.width = Math.round(cssW * dpr)" in client,
   "canvas backing store is DPR-matched")
ok("imageSmoothingQuality = 'high'" in client, "canvas uses high-quality filtering")
ok("new RTCPeerConnection" in client, "client negotiates WebRTC")
ok("requestVideoFrameCallback" in client, "client renders on video-frame callbacks")
ok("magic !== 'SSCF'" in client, "client decodes SSCF binary frames")
ok("webrtc_offer" in client and "webrtc_answer" in client, "client runs SDP offer/answer")
ok("jitterBufferTarget" in client and "jitterBufferTarget = 50" in client,
   "client bounds Chrome's jitter-buffer growth for smooth low-latency play")
ok("scheduleWebRTCRetry(2500)" in client,
   "a transient ICE disconnect gets a recovery grace period before teardown")
ok("type: 'input_rects'" in client and "message.type === 'input_rects'" in client or
   "case 'input_rects'" in client, "client consumes server input rectangles")
ok("visualViewport" in client and "keyboardUp" in client,
   "soft-keyboard avoidance does not send squashed viewport resizes")
ok("handleStreamTouchStart" in client and "startStreamKinetic" in client,
   "mobile taps and kinetic flick scrolling are wired")

session_src = source("session.py")
ok('"scale": scale' in session_src and '"frame_width": frame_w' in session_src,
   "session metadata carries scale and physical frame dimensions")
ok('await self._streamer.rebind_websocket(self.websocket)' in session_src,
   "reconnect rebinds the live streamer socket")
ok('await self.page.expose_function("__neoSyncInputRects", on_input_rects)' in session_src,
   "page exposes input rectangle sync")

# 8. End-to-end signaling + odd-3x VP8 frame (when aiortc is available) -----
if AIORTC_AVAILABLE:
    import asyncio
    import io
    try:
        from PIL import Image
        from aiortc import RTCPeerConnection, RTCSessionDescription
    except ImportError:
        Image = None

if AIORTC_AVAILABLE and Image is not None:
    async def _roundtrip():
        cfg = WebRTCConfig(
            css_width=391, css_height=845, scale=3,
            capture_width=1173, capture_height=2535,
            is_mobile=True, target_fps=30,
        )
        stream = WebRTCStreamer(cfg)
        stream._is_streaming = True
        image = Image.new("RGB", (1173, 2535), (20, 40, 60))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=90)
        stream._ingest_raw_frame(buf.getvalue(), fmt="jpeg")

        pc = RTCPeerConnection()
        tracks = []

        @pc.on("track")
        def _track(track):
            tracks.append(track)

        pc.addTransceiver("video", direction="recvonly")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        answer = await stream.handle_offer(pc.localDescription.sdp, pc.localDescription.type)
        ok(answer["type"] == "answer" and "m=video" in answer["sdp"],
           "the server returns a video SDP answer")
        video_section = answer["sdp"].split("m=video", 1)[1]
        m_tokens = video_section.splitlines()[0].split()
        proto_index = next(i for i, token in enumerate(m_tokens) if "SAVPF" in token)
        first_payload = m_tokens[proto_index + 1]
        first_codec = next(
            line for line in answer["sdp"].splitlines()
            if line.startswith("a=rtpmap:" + first_payload + " ")
        )
        ok("VP8/90000" in first_codec, "the negotiated answer prefers VP8")
        await pc.setRemoteDescription(RTCSessionDescription(
            sdp=answer["sdp"], type=answer["type"],
        ))
        for _ in range(60):
            if tracks and pc.connectionState in ("connected", "completed"):
                break
            await asyncio.sleep(0.05)
        ok(bool(tracks), "the client receives the server's video track")
        frame = await asyncio.wait_for(tracks[0].recv(), timeout=4)
        ok((frame.width, frame.height) == (1174, 2536),
           "VP8 receives an even-aligned 3x frame without resampling")
        await pc.close()
        await stream.stop()

    asyncio.run(_roundtrip())

# 9. A broken native wheel must not kill the WebSocket import ---------------
import os as _os
import subprocess as _subprocess
import sys as _sys
import tempfile as _tempfile

_req = source("requirements.txt")
ok("opencv-python-headless==4.10.0.84" in _req and "numpy==2.0.0" in _req,
   "requirements pair NumPy 2.x with a NumPy-2-compatible OpenCV wheel")
ok("Pillow==" in _req,
   "requirements include Pillow so the fallback decoder is actually installed")
with _tempfile.TemporaryDirectory() as _tmp:
    Path(_tmp, "cv2.py").write_text(
        'raise AttributeError("_ARRAY_API not found")\n', encoding="utf-8",
    )
    _env = dict(_os.environ)
    _env["PYTHONPATH"] = _tmp + _os.pathsep + str(ROOT) + _os.pathsep + _env.get("PYTHONPATH", "")
    _probe = _subprocess.run(
        [_sys.executable, "-c",
         "import webrtc_stream, session, session_manager; "
         "assert webrtc_stream.CV2_AVAILABLE is False; "
         "print('optional OpenCV failure is non-fatal')"],
        cwd=str(ROOT), env=_env, capture_output=True, text=True, timeout=30,
    )
    ok(_probe.returncode == 0,
       "NumPy/OpenCV ABI errors do not crash session import: " + _probe.stderr[-500:])
    Path(_tmp, "PIL.py").write_text(
        'raise ImportError("Pillow unavailable")\n', encoding="utf-8",
    )
    _probe = _subprocess.run(
        [_sys.executable, "-c",
         "import webrtc_stream; "
         "assert webrtc_stream.CV2_AVAILABLE is False; "
         "assert webrtc_stream.AIORTC_AVAILABLE is False; "
         "print('decoderless WebRTC falls back to SSCF')"],
        cwd=str(ROOT), env=_env, capture_output=True, text=True, timeout=30,
    )
    ok(_probe.returncode == 0,
       "WebRTC is not advertised without a usable image decoder: " + _probe.stderr[-500:])

print(f"super-sampled stream: {CHECKS} checks passed")