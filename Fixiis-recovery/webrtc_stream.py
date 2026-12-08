"""
WebRTC Stream - Super-Sampled CDP Screencast over WebRTC
Streams Chrome's compositor output at true Nx super-sampled resolution
(e.g. 3x on phones: 390x844 CSS -> 1170x2532 px; 2x-3x on desktop) over a
high-bitrate WebRTC video track, fitting every viewer's device pixel grid.

Key design:
- Client-sized surface: Chrome opens at the client's CSS-pixel viewport with
  its own devicePixelRatio (fractional Windows display scaling included),
  paired with Emulation.setDeviceMetricsOverride(width=cssW, height=cssH,
  deviceScaleFactor=dpr, mobile=..., screenWidth=cssW, screenHeight=cssH).
- Frame capture: CDP Page.startScreencast WITHOUT maxWidth/maxHeight so Chrome
  emits native (cssW * dpr) x (cssH * dpr) frames without compositor downscaling.
- Static-page seed: Page.captureScreenshot(clip={..., scale: dpr}) guarantees an
  immediate crisp frame even before the page animates, and the watchdog never
  reloads static pages.
- Frame transport: High-bitrate WebRTC video track (VP8 preferred to avoid
  H.264 Level 3.1 portrait resolution caps on 3x phones, even-dimension YUV420p
  padding), with instant pre-WebRTC / fallback binary frame delivery ('SSCF').
"""

import asyncio
import base64
import concurrent.futures
import io
import logging
import os
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

from log_utils import throttled

# Patch aioice STUN transaction timeout issue early
try:
    import aioice_patch  # noqa: F401
except ImportError:
    pass

logger = logging.getLogger(__name__)

# Optional native imaging/WebRTC dependencies must never prevent the session
# module from loading. A common Windows failure is OpenCV 4.9 (built against
# NumPy 1.x) raising ``AttributeError: _ARRAY_API not found`` when imported
# under NumPy 2.x. That is not an ImportError, but the correct response is
# still to disable cv2 and continue with the PIL/WebRTC or SSCF fallback.
_cv2_error = None
try:
    import cv2  # noqa: F401
    CV2_AVAILABLE = True
except Exception as e:
    CV2_AVAILABLE = False
    _cv2_error = e

_pil_error = None
try:
    from PIL import Image  # noqa: F401
    PIL_AVAILABLE = True
except Exception as e:
    PIL_AVAILABLE = False
    _pil_error = e

if not CV2_AVAILABLE:
    if PIL_AVAILABLE:
        logger.warning("OpenCV unavailable (%s); using Pillow image decoding", _cv2_error)
    else:
        logger.warning("OpenCV unavailable (%s); no native image decoder", _cv2_error)
if not PIL_AVAILABLE:
    if CV2_AVAILABLE:
        # Not a warning: OpenCV is the active decoder.  Pillow is only the
        # backup path, and `pip install Pillow` enables it when needed.
        logger.info("Pillow not installed; OpenCV image decoding is active")
    else:
        logger.warning("Pillow unavailable (%s); image decoding disabled", _pil_error)

# aiortc is the WebRTC implementation we use.
try:
    from aiortc import (
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
        VideoStreamTrack,
    )
    from av import VideoFrame
    AIORTC_AVAILABLE = True
except Exception as e:
    AIORTC_AVAILABLE = False
    # These names are only referenced after an AIORTC_AVAILABLE guard.
    RTCConfiguration = RTCIceServer = RTCPeerConnection = None  # type: ignore[assignment]
    RTCRtpSender = RTCSessionDescription = None  # type: ignore[assignment]
    VideoStreamTrack = object  # type: ignore[misc,assignment]
    VideoFrame = None  # type: ignore[assignment]
    logger.warning("aiortc/av not available (%s); using SSCF WebSocket frames", e)

# A WebRTC track still needs a JPEG/PNG decoder. If the native OpenCV wheel
# is broken and Pillow is not installed, advertise WebSocket SSCF fallback
# instead of accepting a WebRTC session that can only emit blank frames.
if AIORTC_AVAILABLE and not (CV2_AVAILABLE or PIL_AVAILABLE):
    AIORTC_AVAILABLE = False
    logger.warning("No usable image decoder; using SSCF WebSocket frames")


def _configure_aiortc_high_bitrate() -> None:
    """Raise aiortc's software encoder bitrates so super-sampled Nx text
    (e.g. 1170x2532 on phones, 2560x1440 on desktop) stays razor-sharp."""
    if not AIORTC_AVAILABLE:
        return
    min_br = int(os.environ.get("WEBRTC_MIN_BITRATE") or 2_500_000)
    def_br = int(os.environ.get("WEBRTC_DEFAULT_BITRATE") or 10_000_000)
    max_br = int(os.environ.get("WEBRTC_MAX_BITRATE") or 25_000_000)
    for mod_name in ("aiortc.codecs.vpx", "aiortc.codecs.h264"):
        try:
            mod = __import__(mod_name, fromlist=["MIN_BITRATE"])
            if hasattr(mod, "MIN_BITRATE"):
                mod.MIN_BITRATE = min_br
            if hasattr(mod, "DEFAULT_BITRATE"):
                mod.DEFAULT_BITRATE = def_br
            if hasattr(mod, "MAX_BITRATE"):
                mod.MAX_BITRATE = max_br
        except Exception:
            pass


_configure_aiortc_high_bitrate()

SSCF_MAGIC = b"SSCF"


def _probe_image_dimensions(data: bytes) -> Tuple[int, int]:
    """Fast header inspection for PNG and JPEG physical pixel dimensions."""
    if not data or len(data) < 24:
        return 0, 0
    # PNG: signature (8) + length (4) + 'IHDR' (4) + width (4) + height (4)
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    # JPEG: scan SOF0..SOF3 / SOF5..SOF7 / SOF9..SOF11 / SOF13..SOF15 markers
    if data[:2] == b"\xff\xd8":
        idx = 2
        n = len(data)
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3,
            0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB,
            0xCD, 0xCE, 0xCF,
        }
        while idx + 9 < n:
            if data[idx] != 0xFF:
                idx += 1
                continue
            while idx < n and data[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = data[idx]
            idx += 1
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", data[idx:idx + 2])[0]
            if seg_len < 2:
                break
            if marker in sof_markers and idx + 7 <= n:
                h, w = struct.unpack(">HH", data[idx + 3:idx + 7])
                return int(w), int(h)
            idx += seg_len
    return 0, 0


def pack_sscf_frame(frame_bytes: bytes, px_w: int, px_h: int, fmt: str = "jpeg", scale: float = 2) -> bytes:
    """Pack a super-sampled CDP frame with a 12-byte self-describing header."""
    fmt_lower = (fmt or "jpeg").lower()
    fmt_code = 1 if fmt_lower == "png" else (2 if fmt_lower == "webp" else 0)
    w16 = max(0, min(65535, int(round(px_w or 0))))
    h16 = max(0, min(65535, int(round(px_h or 0))))
    # The wire header keeps a byte-sized scale for legacy fallback clients;
    # physical width/height above are authoritative for fractional DPRs.
    sc8 = max(1, min(16, int(round(scale or 1))))
    header = struct.pack(">4sHHBBBB", SSCF_MAGIC, w16, h16, fmt_code, sc8, 0, 0)
    return header + frame_bytes


def _even_dimensions(width: int, height: int) -> Tuple[int, int]:
    """Round physical frame dimensions up to the YUV420p even grid."""
    w = max(2, int(width or 0))
    h = max(2, int(height or 0))
    return (w if w % 2 == 0 else w + 1, h if h % 2 == 0 else h + 1)


def _ensure_even_frame(arr):
    """Pad odd physical dimensions by 1 edge pixel so YUV420p encoders
    (VP8 / H.264) never fail on 3x mobile viewports like 393*3=1179."""
    import numpy as np

    h, w = arr.shape[:2]
    ew, eh = _even_dimensions(w, h)
    if eh == h and ew == w:
        return arr
    out = np.empty((eh, ew, arr.shape[2]), dtype=arr.dtype)
    out[:h, :w] = arr
    if eh > h:
        out[h:, :w] = arr[h - 1:h, :w]
    if ew > w:
        out[:, w:] = out[:, w - 1:w]
    return out


def _prefer_vp8_codecs(codecs: list) -> list:
    """Stable VP8-first ordering that keeps associated RTX codecs adjacent."""
    blocks = []
    for codec in codecs or []:
        mime = str(getattr(codec, "mimeType", "") or "").upper()
        if mime == "VIDEO/RTX" and blocks:
            blocks[-1]["codecs"].append(codec)
        else:
            blocks.append({"mime": mime, "codecs": [codec]})

    def rank(mime: str) -> int:
        return {
            "VIDEO/VP8": 0,
            "VIDEO/VP9": 1,
            "VIDEO/H264": 2,
        }.get(mime, 3)

    ordered = []
    for _idx, block in sorted(
        enumerate(blocks),
        key=lambda item: (rank(item[1]["mime"]), item[0]),
    ):
        ordered.extend(block["codecs"])
    return ordered


def _boost_sdp_video_bitrate(sdp: str, max_kbps: int = 20000, start_kbps: int = 10000, min_kbps: int = 2500) -> str:
    """Annotate the video m-section of an SDP answer with high-bitrate hints.

    ``a=fmtp`` must remain unique per payload type. H.264 answers already
    carry one for packetization/profile parameters, so only add the
    Google bitrate hints when the codec does not have an fmtp line yet.
    """
    if not sdp or "m=video" not in sdp:
        return sdp
    lines = sdp.splitlines()
    existing_fmtp = set()
    for line in lines:
        if line.startswith("a=fmtp:"):
            try:
                existing_fmtp.add(line.split(":", 1)[1].split(" ", 1)[0].strip())
            except Exception:
                pass
    out = []
    in_video = False
    added_b_as = False
    for line in lines:
        if line.startswith("m="):
            in_video = line.startswith("m=video")
            added_b_as = False
            out.append(line)
            continue
        out.append(line)
        if in_video and not added_b_as and line.startswith("c=IN "):
            out.append(f"b=AS:{max_kbps}")
            out.append(f"b=TIAS:{max_kbps * 1000}")
            added_b_as = True
        elif in_video and line.startswith("a=rtpmap:") and ("VP8/90000" in line or "VP9/90000" in line or "H264/90000" in line):
            pt = line.split(":", 1)[1].split(" ", 1)[0].strip()
            if pt not in existing_fmtp:
                out.append(
                    f"a=fmtp:{pt} x-google-min-bitrate={min_kbps};"
                    f"x-google-start-bitrate={start_kbps};"
                    f"x-google-max-bitrate={max_kbps}"
                )
                existing_fmtp.add(pt)
    return "\r\n".join(out) + ("\r\n" if sdp.endswith("\n") else "")


@dataclass
class WebRTCConfig:
    """Configuration for super-sampled CDP screencast over WebRTC."""
    # Capture method - "cdp" uses CDP Page.startScreencast
    method: str = "cdp"

    # JPEG @ 92 encodes in ~4ms inside Chrome's compositor (sustaining 30-60fps
    # at 1170x2532 and 2560x1440) with virtually lossless text edges at 2x-3x.
    cdp_format: str = field(default_factory=lambda: (os.environ.get("WEBRTC_CDP_FORMAT") or "jpeg").strip().lower())
    cdp_quality: int = field(default_factory=lambda: int(os.environ.get("WEBRTC_CDP_QUALITY") or 92))
    every_nth_frame: int = 1

    # Target FPS.  High-DPR software VP8 encoding cannot sustain 60 fps on
    # many Windows machines; the session selects a sustainable starting rate
    # and adapts it from measured send throughput.
    target_fps: int = 30

    # Logical CSS viewport (matches viewer window in CSS pixels)
    css_width: int = 0
    css_height: int = 0

    # Client devicePixelRatio (1.0-3.0, fractional values allowed)
    scale: float = 2.0
    is_mobile: bool = False

    # Surface capture dimensions (css_width * scale, css_height * scale)
    capture_width: int = 0
    capture_height: int = 0

    # When True (default), omit maxWidth/maxHeight from Page.startScreencast so
    # Chrome's compositor emits native super-sampled (css * scale) frames.
    supersample: bool = True

    # Frame queue size - minimal for real-time interactive responsiveness
    max_queue_size: int = 2

    # Watchdog threshold (seconds)
    watchdog_timeout: float = 6.0
    watchdog_reload_after: int = 3

    # ICE servers for NAT traversal
    ice_servers: list = field(default_factory=lambda: [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
        {"urls": "stun:stun2.l.google.com:19302"},
        {"urls": "stun:stun3.l.google.com:19302"},
        {"urls": "stun:stun4.l.google.com:19302"},
    ])

    frame_acquire_timeout: float = 0.1
    enable_frame_smoothing: bool = True
    debug: bool = False


def _normalize_webrtc_config_dict(config: Dict[str, Any]) -> WebRTCConfig:
    """Normalize a configuration dictionary into a WebRTCConfig dataclass."""
    alias_map = {
        "iceServers": "ice_servers",
        "targetFps": "target_fps",
        "captureWidth": "capture_width",
        "captureHeight": "capture_height",
        "cssWidth": "css_width",
        "cssHeight": "css_height",
        "isMobile": "is_mobile",
        "maxQueueSize": "max_queue_size",
        "watchdogTimeout": "watchdog_timeout",
        "watchdogReloadAfter": "watchdog_reload_after",
        "frameAcquireTimeout": "frame_acquire_timeout",
        "enableFrameSmoothing": "enable_frame_smoothing",
        "everyNthFrame": "every_nth_frame",
    }
    normalized = {}
    for key, value in config.items():
        mapped = alias_map.get(key, key)
        normalized[mapped] = value
    valid_keys = set(WebRTCConfig.__dataclass_fields__.keys())
    normalized = {k: v for k, v in normalized.items() if k in valid_keys}
    return WebRTCConfig(**normalized)


class CDPVideoTrack(VideoStreamTrack):
    """
    Custom VideoStreamTrack that pulls super-sampled CDP screencast frames
    from an asyncio.Queue and yields even-dimension VideoFrames for WebRTC.
    """

    kind = "video"

    def __init__(
        self,
        frame_queue: asyncio.Queue,
        framerate: int = 30,
        initial_frame_bytes: Optional[bytes] = None,
        fallback_size: Tuple[int, int] = (1280, 720),
    ):
        if AIORTC_AVAILABLE:
            super().__init__()
        self.frame_queue = frame_queue
        self.framerate = max(1, int(framerate or 30))
        self._frame_count = 0
        self._last_log_time = 0.0
        self._last_frame_buffer = None
        # Sender-side timing.  Screencast capture FPS says nothing about how
        # fast aiortc can decode and VP8-encode those frames; these measured
        # values drive the session's adaptive frame-rate controller.
        self._sent_frames = 0
        self._last_recv_at = 0.0
        self._send_interval_avg = 0.0
        self._decode_ms_avg = 0.0
        # JPEG/PNG decode of a 3x surface is CPU-heavy (often 10-30 ms).
        # Doing it inline in the asyncio loop stalls websocket input and ICE
        # timers; a single private worker keeps decode off the event loop
        # without spawning a new thread per frame.
        self._decode_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._fallback_size = (
            max(2, int(fallback_size[0]) & ~1),
            max(2, int(fallback_size[1]) & ~1),
        )
        if initial_frame_bytes:
            decoded = self._decode_to_video_frame(initial_frame_bytes)
            if decoded is not None:
                self._last_frame_buffer = decoded

    def seed_frame(self, raw_bytes: bytes) -> None:
        """Seed or update the latest frame buffer (e.g. on PeerConnection reconnect)."""
        if not raw_bytes or not AIORTC_AVAILABLE:
            return
        decoded = self._decode_to_video_frame(raw_bytes)
        if decoded is not None:
            self._last_frame_buffer = decoded

    def _decode_to_video_frame(self, data: bytes):
        if not data or not AIORTC_AVAILABLE:
            return None
        import numpy as np

        if CV2_AVAILABLE:
            try:
                import cv2
                arr = np.frombuffer(data, dtype=np.uint8)
                img_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if img_bgr is not None:
                    img_bgr = _ensure_even_frame(img_bgr)
                    return VideoFrame.from_ndarray(img_bgr, format="bgr24")
            except Exception as e:
                throttled(logger, "webrtc-cv2-decode", "CDPVideoTrack cv2 decode failed: %s", e)

        if PIL_AVAILABLE:
            try:
                from PIL import Image
                img = Image.open(io.BytesIO(data))
                img_rgb = np.array(img.convert("RGB"))
                img_rgb = _ensure_even_frame(img_rgb)
                return VideoFrame.from_ndarray(img_rgb, format="rgb24")
            except Exception as e:
                throttled(logger, "webrtc-pil-decode", "CDPVideoTrack PIL decode failed: %s", e)

        return None

    async def _decode_frame_async(self, data: bytes):
        if self._decode_executor is None:
            self._decode_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="sscf-decode",
            )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._decode_executor, self._decode_to_video_frame, data,
        )

    def stop(self) -> None:
        try:
            parent_stop = getattr(super(), "stop", None)
            if callable(parent_stop):
                parent_stop()
        finally:
            executor = self._decode_executor
            self._decode_executor = None
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    executor.shutdown(wait=False)
                except Exception:
                    pass

    def sender_stats(self) -> Dict[str, float]:
        """Measured WebRTC sender throughput, not screencast capture FPS."""
        interval = self._send_interval_avg
        fps = (1.0 / interval) if interval > 0 else 0.0
        return {
            "send_fps": round(fps, 1),
            "decode_ms": round(self._decode_ms_avg, 2),
            "sent_frames": int(self._sent_frames),
        }

    async def recv(self):
        """Return the freshest decoded VideoFrame immediately (latest-wins)."""
        import numpy as np

        pts, time_base = await self.next_timestamp()

        latest_bytes = None
        # Wait briefly if we have no cached frame yet so Frame #1 doesn't flash black
        if self._last_frame_buffer is None:
            try:
                latest_bytes = await asyncio.wait_for(self.frame_queue.get(), timeout=0.08)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                latest_bytes = None

        while True:
            try:
                latest_bytes = self.frame_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        frame = None
        if latest_bytes is not None:
            decode_started = time.perf_counter()
            frame = await self._decode_frame_async(latest_bytes)
            decode_ms = (time.perf_counter() - decode_started) * 1000.0
            if self._decode_ms_avg <= 0:
                self._decode_ms_avg = decode_ms
            else:
                self._decode_ms_avg = (self._decode_ms_avg * 0.85) + (decode_ms * 0.15)
            if frame is not None:
                self._frame_count += 1
                self._last_frame_buffer = frame

        if frame is None:
            if self._last_frame_buffer is not None:
                frame = self._last_frame_buffer
            else:
                fw, fh = self._fallback_size
                blank = np.zeros((fh, fw, 3), dtype=np.uint8)
                frame = VideoFrame.from_ndarray(blank, format="rgb24")

        now = time.perf_counter()
        if self._last_recv_at > 0:
            interval = now - self._last_recv_at
            if interval > 0:
                if self._send_interval_avg <= 0:
                    self._send_interval_avg = interval
                else:
                    self._send_interval_avg = (self._send_interval_avg * 0.85) + (interval * 0.15)
        self._last_recv_at = now
        self._sent_frames += 1
        frame.pts = pts
        frame.time_base = time_base
        return frame


class WebRTCStreamer:
    """
    Super-sampled CDP screencast streamer with WebRTC video transport and
    instant pre-WebRTC / fallback binary WebSocket delivery ('SSCF').
    """

    def __init__(self, config: Optional[WebRTCConfig] = None):
        if isinstance(config, dict):
            config = _normalize_webrtc_config_dict(config)
        self.config = config or WebRTCConfig()
        try:
            configured_scale = float(self.config.scale or 1)
        except (TypeError, ValueError):
            configured_scale = 1.0
        if configured_scale != configured_scale or configured_scale <= 0:
            configured_scale = 1.0
        self.config.scale = max(1.0, min(3.0, configured_scale))

        if self.config.css_width <= 0 and self.config.capture_width > 0:
            self.config.css_width = max(1, int(round(self.config.capture_width / self.config.scale)))
        if self.config.css_height <= 0 and self.config.capture_height > 0:
            self.config.css_height = max(1, int(round(self.config.capture_height / self.config.scale)))

        self._page = None
        self._websocket = None
        self._pc = None
        self._video_track: Optional[CDPVideoTrack] = None
        self._admin_frame_callback: Optional[Callable] = None

        # Queue feeding WebRTC CDPVideoTrack
        self._frame_queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, self.config.max_queue_size))
        # Latest-wins 1-slot queue feeding instant/fallback binary WebSocket sender
        self._ws_fallback_queue: asyncio.Queue = asyncio.Queue(maxsize=1)

        # Cached most recent raw compressed frame + measured dimensions
        self._latest_raw_frame: Optional[bytes] = None
        self._latest_frame_size: Tuple[int, int] = (0, 0)
        self._latest_frame_fmt: str = self.config.cdp_format

        # CDP screencast state
        self._cdp_client = None
        self._screencast_running = False

        # Lifecycle
        self._is_streaming = False
        self._started_at: float = 0.0
        self._last_frame_time: float = 0.0
        self._offer_lock = asyncio.Lock()

        # Tasks
        self._watchdog_task: Optional[asyncio.Task] = None
        self._keepalive_task: Optional[asyncio.Task] = None
        self._screenshot_task: Optional[asyncio.Task] = None
        self._ws_fallback_task: Optional[asyncio.Task] = None
        self._seed_task: Optional[asyncio.Task] = None
        self._nudge_task: Optional[asyncio.Task] = None
        self._capture_still_lock = asyncio.Lock()
        self._capture_still_active = False
        self._shutdown_event = asyncio.Event()

        # Stats
        self._stats = {
            "frames_received": 0,
            "frames_dropped": 0,
            "frames_throttled": 0,
            "frames_sent": 0,
            "ws_fallback_sent": 0,
            "screencast_restarts": 0,
            "webrtc_state": "new" if AIORTC_AVAILABLE else "ws_fallback",
        }
        # CDP screencasts can arrive at the display refresh rate even when a
        # slower WebRTC encoder cannot consume them.  Ack every frame but only
        # base64-decode/ingest at the configured target rate.
        self._next_capture_accept_at = 0.0

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self, page, websocket: Any) -> bool:
        """Attach to `page`, configure super-sampled viewport metrics, and start
        CDP screencast + WebRTC signaling readiness."""
        try:
            if not page or page.is_closed():
                logger.error("Cannot start WebRTC stream: page is closed")
                return False

            self._page = page
            self._websocket = websocket
            self._is_streaming = True
            self._started_at = time.time()
            self._shutdown_event.clear()
            self._last_frame_time = time.time()

            if self.config.css_width <= 0 or self.config.css_height <= 0:
                self.config.css_width = 1280
                self.config.css_height = 720
            if self.config.capture_width <= 0 or self.config.capture_height <= 0:
                self.config.capture_width = int(round(self.config.css_width * self.config.scale))
                self.config.capture_height = int(round(self.config.css_height * self.config.scale))

            # Start instant pre-WebRTC / fallback binary sender task
            self._ws_fallback_task = asyncio.create_task(self._ws_fallback_loop())

            method = (getattr(self.config, "method", "cdp") or "cdp").lower()
            if method == "screenshot":
                ok = await self._start_screenshot_capture()
            else:
                ok = await self._start_cdp_screencast()
            if not ok:
                logger.error("Failed to start frame source for WebRTC stream")
                await self.stop()
                return False

            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())
            return True

        except Exception as e:
            logger.error(f"WebRTC streamer start failed: {e}")
            await self.stop()
            return False

    def enable_frame_callback(self, enabled: bool = True) -> None:
        return None

    def set_frame_callback(self, callback) -> None:
        self._admin_frame_callback = callback
        return None

    def set_target_fps(self, fps: int) -> None:
        """Apply an adaptive rate to both capture throttling and VP8 pacing."""
        try:
            value = max(1, min(120, int(fps)))
        except (TypeError, ValueError):
            return
        self.config.target_fps = value
        if self._video_track is not None:
            self._video_track.framerate = value
        # Do not let an old timestamp force/suppress the next frame after a
        # rate change.  The following capture starts a fresh cadence.
        self._next_capture_accept_at = 0.0

    async def rebind_websocket(self, websocket: Any) -> None:
        """Re-bind control/fallback WebSocket on client reconnect and close stale PC."""
        self._websocket = websocket
        await self._close_pc()
        self._stats["webrtc_state"] = "new" if AIORTC_AVAILABLE else "ws_fallback"

        # Immediately push cached super-sampled frame so the reconnected client
        # paints in <50ms while WebRTC renegotiates in the background!
        if self._latest_raw_frame:
            self._enqueue_ws_fallback(self._latest_raw_frame, self._latest_frame_size, self._latest_frame_fmt)
        else:
            asyncio.create_task(self._ensure_initial_frame(delay=0.01))

    async def switch_page(self, new_page) -> bool:
        """Switch the active CDP screencast source to a newly opened tab/popup
        while keeping the live WebRTC PeerConnection intact."""
        if not new_page or new_page.is_closed():
            return False
        self._page = new_page
        await self._stop_cdp_screencast()
        ok = await self._start_cdp_screencast()
        if ok:
            asyncio.create_task(self._ensure_initial_frame(delay=0.05))
        return ok

    async def _close_pc(self) -> None:
        pc = self._pc
        self._pc = None
        track = self._video_track
        self._video_track = None
        if track is not None:
            try:
                track.stop()
            except Exception:
                pass
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass

    async def stop(self):
        """Stop streaming, close CDP session, WebRTC PeerConnection, and tasks."""
        self._is_streaming = False
        self._shutdown_event.set()

        for task in (
            self._watchdog_task,
            self._keepalive_task,
            self._screenshot_task,
            self._ws_fallback_task,
            self._seed_task,
            self._nudge_task,
        ):
            if task and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    pass

        self._watchdog_task = None
        self._keepalive_task = None
        self._screenshot_task = None
        self._ws_fallback_task = None
        self._seed_task = None
        self._nudge_task = None

        await self._stop_cdp_screencast()
        await self._close_pc()

        self._page = None
        self._websocket = None

    # ------------------------------------------------------------------ #
    # WebRTC signaling
    # ------------------------------------------------------------------ #

    async def handle_offer(self, sdp: str, sdp_type: str = "offer") -> Dict[str, str]:
        """Process SDP offer from client, creating a fresh high-bitrate
        RTCPeerConnection and returning the SDP answer."""
        if not AIORTC_AVAILABLE:
            raise RuntimeError("aiortc is not installed on server")

        async with self._offer_lock:
            # Always replace any previous PeerConnection cleanly so page
            # refreshes, ICE restarts, and mobile Wi-Fi <-> cellular handoffs succeed.
            await self._close_pc()

            ice_servers = [
                RTCIceServer(**server) if isinstance(server, dict) else server
                for server in (self.config.ice_servers or [])
            ]
            peer_config = RTCConfiguration(iceServers=ice_servers)
            pc = RTCPeerConnection(peer_config)
            self._pc = pc
            self._stats["webrtc_state"] = "connecting"

            fallback_w = max(2, int(round(self.config.capture_width or (self.config.css_width * self.config.scale) or 1280)))
            fallback_h = max(2, int(round(self.config.capture_height or (self.config.css_height * self.config.scale) or 720)))

            self._video_track = CDPVideoTrack(
                frame_queue=self._frame_queue,
                framerate=self.config.target_fps,
                initial_frame_bytes=self._latest_raw_frame,
                fallback_size=(fallback_w, fallback_h),
            )
            sender = pc.addTrack(self._video_track)

            # Prefer VP8 ahead of H.264 so tall 3x portrait phone surfaces
            # (e.g. 1170x2532, 1290x2796) never hit H.264 Baseline Level 3.1
            # macroblock/dimension caps on iOS Safari or OpenH264.
            try:
                transceiver = next(
                    (t for t in pc.getTransceivers() if t.sender == sender),
                    None,
                )
                if transceiver is not None and hasattr(RTCRtpSender, "getCapabilities"):
                    caps = RTCRtpSender.getCapabilities("video")
                    if caps and getattr(caps, "codecs", None):
                        preferred = _prefer_vp8_codecs(caps.codecs)
                        if len(preferred) == len(caps.codecs):
                            transceiver.setCodecPreferences(preferred)
            except Exception as codec_err:
                logger.debug(f"Codec preference tuning skipped: {codec_err}")

            @pc.on("connectionstatechange")
            async def on_connectionstatechange():
                if self._pc is not pc:
                    return
                state = pc.connectionState
                self._stats["webrtc_state"] = state
                if state in ("connected", "completed"):
                    logger.debug("WebRTC connected successfully (%sx%s @ %dx)",
                                 self.config.css_width, self.config.css_height, self.config.scale)
                    # Trigger a fresh frame right as WebRTC goes live so the
                    # receiver decoder immediately gets a crisp full-res keyframe.
                    asyncio.create_task(self.nudge_repaint())
                elif state in ("failed", "closed"):
                    logger.warning(f"WebRTC connection state={state}; WS binary fallback active")
                    if self._latest_raw_frame:
                        self._enqueue_ws_fallback(
                            self._latest_raw_frame, self._latest_frame_size, self._latest_frame_fmt
                        )

            offer = RTCSessionDescription(sdp=sdp, type=sdp_type or "offer")
            await pc.setRemoteDescription(offer)

            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)

            answer_sdp = _boost_sdp_video_bitrate(pc.localDescription.sdp)
            return {
                "sdp": answer_sdp,
                "type": pc.localDescription.type,
            }

    async def add_ice_candidate(self, candidate_data: Any) -> None:
        """Add a trickle ICE candidate from the client (properly parsed for aiortc)."""
        if not self._pc or not AIORTC_AVAILABLE or not candidate_data:
            return
        try:
            from aiortc.sdp import candidate_from_sdp

            if isinstance(candidate_data, str):
                cand_str = candidate_data
                sdp_mid = "0"
                sdp_mline_index = 0
            elif isinstance(candidate_data, dict):
                cand_str = candidate_data.get("candidate") or ""
                sdp_mid = candidate_data.get("sdpMid")
                sdp_mline_index = candidate_data.get("sdpMLineIndex")
            else:
                return

            cand_str = cand_str.strip()
            if not cand_str:
                # End-of-candidates signal
                return
            if cand_str.startswith("candidate:"):
                cand_str = cand_str[len("candidate:"):]

            ice_cand = candidate_from_sdp(cand_str)
            ice_cand.sdpMid = sdp_mid
            ice_cand.sdpMLineIndex = int(sdp_mline_index) if sdp_mline_index is not None else 0
            await self._pc.addIceCandidate(ice_cand)
        except Exception as e:
            logger.debug(f"add_ice_candidate ignored: {e}")

    # ------------------------------------------------------------------ #
    # Super-sampled CDP screencast & viewport control
    # ------------------------------------------------------------------ #

    async def _apply_cdp_emulation(self) -> None:
        """Pin the client's CSS viewport and its own DPR on CDP."""
        if not self._cdp_client or self.config.css_width <= 0 or self.config.css_height <= 0:
            return
        w = max(1, int(self.config.css_width))
        h = max(1, int(self.config.css_height))
        scale = float(self.config.scale)
        mobile = bool(self.config.is_mobile)
        orientation = "portraitPrimary" if (mobile and h >= w) else (
            "landscapePrimary" if w >= h else "portraitPrimary"
        )
        try:
            await self._cdp_client.send("Emulation.setDeviceMetricsOverride", {
                "width": w,
                "height": h,
                "deviceScaleFactor": scale,
                "mobile": mobile,
                "screenWidth": w,
                "screenHeight": h,
                "screenOrientation": {"angle": 0, "type": orientation},
            })
            if mobile:
                await self._cdp_client.send("Emulation.setTouchEmulationEnabled", {
                    "enabled": True,
                    "maxTouchPoints": 5,
                })
        except Exception as e:
            logger.debug(f"Emulation.setDeviceMetricsOverride note: {e}")

    def _build_screencast_params(self) -> Dict[str, Any]:
        """Build Page.startScreencast parameters.

        CRITICAL (supersample-chrome-cdp): Do NOT pass maxWidth / maxHeight when
        super-sampling! Chrome downscales the compositor surface whenever
        maxWidth/maxHeight are smaller than (cssWidth * scale, cssHeight * scale).
        """
        fmt = (self.config.cdp_format or "jpeg").lower()
        if fmt not in ("jpeg", "png"):
            fmt = "jpeg"
        params: Dict[str, Any] = {
            "format": fmt,
            "everyNthFrame": max(1, int(self.config.every_nth_frame or 1)),
        }
        if fmt == "jpeg":
            params["quality"] = max(50, min(100, int(self.config.cdp_quality or 92)))
        if not self.config.supersample and self.config.capture_width > 0 and self.config.capture_height > 0:
            params["maxWidth"] = int(self.config.capture_width)
            params["maxHeight"] = int(self.config.capture_height)
        return params

    async def _start_cdp_screencast(self) -> bool:
        """Attach CDP session, enforce super-sampled viewport metrics, and start screencast."""
        try:
            await self._stop_cdp_screencast()

            if not self._page or self._page.is_closed():
                return False

            self._cdp_client = await self._page.context.new_cdp_session(self._page)
            self._cdp_client.on("Page.screencastFrame", self._on_screencast_frame)

            await self._cdp_client.send("Page.enable")
            await self._apply_cdp_emulation()
            # Mark the source live before starting it: the first
            # Page.screencastFrame can arrive immediately after this command,
            # and its ack must not be dropped behind a later assignment.
            self._screencast_running = True
            await self._cdp_client.send("Page.startScreencast", self._build_screencast_params())

            while not self._frame_queue.empty():
                try:
                    self._frame_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

            self._last_frame_time = time.time()

            # Guarantee an immediate crisp Nx frame even if the page is static!
            if self._seed_task and not self._seed_task.done():
                self._seed_task.cancel()
            self._seed_task = asyncio.create_task(self._ensure_initial_frame(delay=0.12))
            return True

        except Exception as e:
            logger.error(f"CDP screencast start failed: {e}")
            self._cdp_client = None
            return False

    async def _stop_cdp_screencast(self):
        """Stop CDP screencast and detach the dedicated CDP session."""
        self._screencast_running = False
        cdp = self._cdp_client
        self._cdp_client = None
        if cdp:
            try:
                await cdp.send("Page.stopScreencast")
            except Exception:
                pass
            try:
                await cdp.detach()
            except Exception:
                pass

    async def capture_still(self) -> Optional[bytes]:
        """Capture an explicit super-sampled still via Page.captureScreenshot
        at scale=N (Strategy B from supersample-chrome-cdp) for static pages.

        Only one capture may be in flight.  Navigation, keyboard, click and
        watchdog nudges can otherwise stack identical full-resolution
        screenshots on the CDP socket at exactly the moment input needs it.
        """
        if not self._cdp_client or not self._is_streaming:
            return None
        # Set the flag before the first await: two tasks on one event loop
        # cannot both pass this check.  The lock is retained for callers from
        # different loops/threads; the flag is the cheap same-loop fast path.
        if getattr(self, "_capture_still_active", False):
            return None
        self._capture_still_active = True
        try:
            async with self._capture_still_lock:
                try:
                    fmt = (self.config.cdp_format or "jpeg").lower()
                    if fmt not in ("jpeg", "png"):
                        fmt = "jpeg"
                    params: Dict[str, Any] = {
                        "format": fmt,
                        "captureBeyondViewport": False,
                        "fromSurface": True,
                    }
                    if fmt == "jpeg":
                        params["quality"] = max(60, min(100, int(self.config.cdp_quality or 92)))
                    if self.config.css_width > 0 and self.config.css_height > 0:
                        params["clip"] = {
                            "x": 0,
                            "y": 0,
                            "width": float(self.config.css_width),
                            "height": float(self.config.css_height),
                            "scale": float(self.config.scale),
                        }
                    res = await asyncio.wait_for(
                        self._cdp_client.send("Page.captureScreenshot", params),
                        timeout=4.0,
                    )
                    b64 = (res or {}).get("data")
                    if not b64:
                        return None
                    raw = base64.b64decode(b64) if isinstance(b64, str) else b64
                    self._ingest_raw_frame(raw, fmt=fmt)
                    return raw
                except Exception as e:
                    logger.debug(f"capture_still skipped: {e}")
                    return None
        finally:
            self._capture_still_active = False

    async def _ensure_initial_frame(self, delay: float = 0.12) -> None:
        """Ensure Frame #1 arrives promptly even on a 100% static document."""
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if not self._is_streaming:
                return
            if self._latest_raw_frame is None:
                await self.capture_still()
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def nudge_repaint(self) -> None:
        """Request a fresh frame after navigation, resize, or WebRTC connect.

        Input handlers call this on clicks, keystrokes and mouse-up.  Without
        coalescing, a fast typist starts dozens of 60 ms timers and potentially
        dozens of full super-sampled screenshot captures, all competing with
        the screencast and the input path itself.  Concurrent nudges share one
        worker; a direct caller still waits for that worker to finish.
        """
        if not self._is_streaming:
            return
        task = self._nudge_task
        if task is None or task.done():
            self._nudge_task = asyncio.create_task(self._nudge_repaint_once())
            task = self._nudge_task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # A cancelled websocket/input caller must not cancel the shared
            # repaint for the other callers awaiting the same frame.
            raise

    async def _nudge_repaint_once(self) -> None:
        before = self._stats["frames_received"]
        await asyncio.sleep(0.06)
        if self._stats["frames_received"] == before:
            await self.capture_still()

    # ------------------------------------------------------------------ #
    # Frame ingestion + WebRTC queue + instant/fallback WS binary relay
    # ------------------------------------------------------------------ #

    def _enqueue_ws_fallback(self, frame_bytes: bytes, dims: Tuple[int, int], fmt: str) -> None:
        if self.webrtc_ready:
            return
        while not self._ws_fallback_queue.empty():
            try:
                self._ws_fallback_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            self._ws_fallback_queue.put_nowait((frame_bytes, dims, fmt))
        except asyncio.QueueFull:
            pass

    async def _ws_fallback_loop(self) -> None:
        """Deliver super-sampled 'SSCF' binary frames over WebSocket ONLY before
        WebRTC reaches 'connected' (for <80ms first paint) or if WebRTC is down."""
        min_interval = 1.0 / 30.0
        last_sent = 0.0
        while self._is_streaming and not self._shutdown_event.is_set():
            try:
                frame_bytes, dims, fmt = await self._ws_fallback_queue.get()
                if self.webrtc_ready:
                    continue
                ws = self._websocket
                if not ws:
                    continue
                now = time.monotonic()
                wait = min_interval - (now - last_sent)
                if wait > 0:
                    await asyncio.sleep(wait)
                    while not self._ws_fallback_queue.empty():
                        try:
                            frame_bytes, dims, fmt = self._ws_fallback_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    if self.webrtc_ready:
                        continue
                px_w, px_h = dims
                if px_w <= 0 or px_h <= 0:
                    px_w = int(round(self.config.capture_width or (self.config.css_width * self.config.scale)))
                    px_h = int(round(self.config.capture_height or (self.config.css_height * self.config.scale)))
                packet = pack_sscf_frame(frame_bytes, px_w, px_h, fmt=fmt, scale=self.config.scale)
                await ws.send_bytes(packet)
                last_sent = time.monotonic()
                self._stats["ws_fallback_sent"] += 1
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(0.1)

    def _ingest_raw_frame(self, frame_bytes: bytes, fmt: Optional[str] = None) -> None:
        if not frame_bytes:
            return
        fmt_effective = (fmt or self.config.cdp_format or "jpeg").lower()
        dims = _probe_image_dimensions(frame_bytes)
        if dims[0] > 0 and dims[1] > 0:
            self._latest_frame_size = dims
            self.config.capture_width, self.config.capture_height = dims
        elif self._latest_frame_size == (0, 0):
            dims = (
                int(round(self.config.capture_width or (self.config.css_width * self.config.scale))),
                int(round(self.config.capture_height or (self.config.css_height * self.config.scale))),
            )
            self._latest_frame_size = dims

        self._latest_raw_frame = frame_bytes
        self._latest_frame_fmt = fmt_effective
        self._last_frame_time = time.time()
        self._stats["frames_received"] += 1

        self._push_frame(frame_bytes)
        if not self.webrtc_ready:
            self._enqueue_ws_fallback(frame_bytes, self._latest_frame_size, fmt_effective)

    def _push_frame(self, frame_bytes: bytes):
        """Push a raw frame into the WebRTC video track queue (latest-wins)."""
        try:
            self._frame_queue.put_nowait(frame_bytes)
        except asyncio.QueueFull:
            try:
                self._frame_queue.get_nowait()
                self._stats["frames_dropped"] += 1
                self._frame_queue.put_nowait(frame_bytes)
            except asyncio.QueueEmpty:
                pass

    def _on_screencast_frame(self, frame_data: Dict[str, Any]):
        """CDP Page.screencastFrame handler — acks immediately, then keeps the
        newest frame within the encoder's sustainable cadence."""
        try:
            image_data = frame_data.get("data", "")
            session_id = frame_data.get("sessionId", "")
            if not image_data or not session_id:
                return

            # Acking first is important: Chrome must keep producing damage
            # even when we intentionally discard surplus frames.
            if self._cdp_client and self._screencast_running:
                asyncio.create_task(self._ack_frame_fast(session_id))

            now = time.monotonic()
            target_fps = max(1, min(120, int(self.config.target_fps or 30)))
            period = 1.0 / target_fps
            # Phase-carry the accept schedule instead of measuring only from
            # the last accepted frame.  The old threshold rounded 45 fps down
            # to 30 fps on a 60 Hz compositor; this keeps the requested cadence
            # for 24/30/45/60 and skips the surplus before base64 decode.
            next_accept = getattr(self, "_next_capture_accept_at", 0.0)
            if next_accept > 0 and (now + 0.001) < next_accept:
                self._stats["frames_throttled"] = self._stats.get("frames_throttled", 0) + 1
                return
            if next_accept <= 0 or now > next_accept + period:
                self._next_capture_accept_at = now + period
            else:
                self._next_capture_accept_at = next_accept + period

            frame_bytes = base64.b64decode(image_data) if isinstance(image_data, str) else image_data
            self._ingest_raw_frame(frame_bytes, fmt=self.config.cdp_format)
        except Exception as e:
            if self.config.debug:
                logger.debug(f"_on_screencast_frame error: {e}")

    async def _ack_frame_fast(self, session_id: str):
        try:
            if self._cdp_client and self._screencast_running:
                await self._cdp_client.send("Page.screencastFrameAck", {"sessionId": session_id})
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Screenshot fallback source (optional mode)
    # ------------------------------------------------------------------ #

    async def _start_screenshot_capture(self) -> bool:
        try:
            if self._screenshot_task and not self._screenshot_task.done():
                self._screenshot_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(self._screenshot_task), timeout=1.0)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    pass
            self._screencast_running = True
            self._screenshot_task = asyncio.create_task(self._screenshot_capture_loop())
            return True
        except Exception as e:
            logger.error(f"WebRTC screenshot capture start failed: {e}")
            return False

    async def _screenshot_capture_loop(self):
        frame_interval = 1.0 / max(1, min(30, self.config.target_fps))
        consecutive_errors = 0
        while self._is_streaming and not self._shutdown_event.is_set():
            start_time = time.time()
            try:
                screenshot_kwargs = {"type": "png", "full_page": False, "scale": "device"}
                try:
                    screenshot = await asyncio.wait_for(
                        self._page.screenshot(**screenshot_kwargs),
                        timeout=10.0,
                    )
                except TypeError:
                    screenshot_kwargs.pop("scale", None)
                    screenshot = await asyncio.wait_for(
                        self._page.screenshot(**screenshot_kwargs),
                        timeout=10.0,
                    )
                except Exception as e:
                    throttled(logger, "webrtc-shot-fail", "WebRTC screenshot capture failed: %s", e)
                    consecutive_errors += 1
                    await asyncio.sleep(0.25)
                    continue
                if screenshot:
                    self._ingest_raw_frame(screenshot, fmt="png")
                    consecutive_errors = 0
            except asyncio.TimeoutError:
                throttled(logger, "webrtc-shot-timeout", "WebRTC screenshot frame timeout")
                consecutive_errors += 1
            except Exception as e:
                error_str = str(e)
                if any(x in error_str for x in ("TargetClosedError", "target closed", "page has been closed", "context has been closed")):
                    break
                throttled(logger, "webrtc-shot-err", "WebRTC screenshot frame error: %s", e)
                consecutive_errors += 1
            if consecutive_errors >= 10:
                break
            elapsed = time.time() - start_time
            await asyncio.sleep(max(0.0, frame_interval - elapsed))

    # ------------------------------------------------------------------ #
    # Safe Watchdog & Keepalive (NEVER reloads static pages!)
    # ------------------------------------------------------------------ #

    async def _watchdog_loop(self):
        """Monitor CDP session health WITHOUT reloading static pages.

        Note (supersample-chrome-cdp Gotcha #1 & #3):
        Page.startScreencast is damage-driven and legitimately emits zero frames
        while a page is visually static (CDPVideoTrack continues pacing the last
        decoded frame over WebRTC). We NEVER call page.reload() here; we only
        re-attach/re-enable screencast if no initial frame ever arrived or the
        CDP session died.
        """
        while self._is_streaming and not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(2.0)
                if not self._is_streaming or not self._page or self._page.is_closed():
                    continue

                now = time.time()
                gap = now - self._last_frame_time if self._last_frame_time else 999.0

                # Case 1: Never received a single frame after startup -> capture still / restart screencast
                if self._latest_raw_frame is None and gap > 1.5:
                    still = await self.capture_still()
                    if still is None and gap > self.config.watchdog_timeout:
                        self._stats["screencast_restarts"] += 1
                        await self._start_cdp_screencast()
                    continue

                # Case 2: Periodically verify the CDP session is still responsive
                if gap > max(15.0, self.config.watchdog_timeout * 3) and self._cdp_client:
                    try:
                        await asyncio.wait_for(
                            self._cdp_client.send("Page.getLayoutMetrics"),
                            timeout=3.0,
                        )
                    except Exception:
                        self._stats["screencast_restarts"] += 1
                        await self._start_cdp_screencast()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"watchdog note: {e}")
                await asyncio.sleep(1.0)

    async def _keepalive_loop(self):
        """Send lightweight periodic stats keepalive over control WebSocket."""
        while self._is_streaming and not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(15.0)
                if self._websocket and self._is_streaming:
                    try:
                        await self._websocket.send_json({
                            "type": "webrtc_keepalive",
                            "stats": self.get_stats(),
                        })
                    except Exception:
                        pass
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Dynamic Viewport Resize (orientation change / window resize)
    # ------------------------------------------------------------------ #

    async def update_viewport(self, css_width: int, css_height: int, scale: Optional[float] = None):
        """Update logical CSS viewport, re-apply the client DPR, and restart
        Page.startScreencast WITHOUT maxWidth/maxHeight."""
        if css_width <= 0 or css_height <= 0:
            return

        try:
            requested_scale = float(scale if scale is not None else self.config.scale)
        except (TypeError, ValueError):
            requested_scale = float(self.config.scale or 1)
        new_scale = max(1.0, min(3.0, requested_scale))
        if (
            abs(css_width - self.config.css_width) < 2
            and abs(css_height - self.config.css_height) < 2
            and new_scale == self.config.scale
        ):
            return

        self.config.css_width = int(css_width)
        self.config.css_height = int(css_height)
        self.config.scale = new_scale
        self.config.capture_width = int(round(self.config.css_width * self.config.scale))
        self.config.capture_height = int(round(self.config.css_height * self.config.scale))

        if self._screencast_running and self._cdp_client:
            try:
                await self._cdp_client.send("Page.stopScreencast")
            except Exception:
                pass
            try:
                await self._cdp_client.send("Page.enable")
                await self._apply_cdp_emulation()
                await self._cdp_client.send("Page.startScreencast", self._build_screencast_params())
                self._last_frame_time = time.time()
                asyncio.create_task(self.nudge_repaint())
            except Exception as e:
                logger.warning(f"update_viewport restart: {e}")
                await self._start_cdp_screencast()

    def get_stats(self) -> Dict[str, Any]:
        elapsed = time.time() - self._started_at if self._started_at else 0
        fw, fh = self._latest_frame_size
        if fw <= 0 or fh <= 0:
            fw = self.config.capture_width
            fh = self.config.capture_height
        video_track = getattr(self, "_video_track", None)
        sender = video_track.sender_stats() if video_track is not None else {}
        return {
            "method": "webrtc" if AIORTC_AVAILABLE else "cdp_sscf",
            "cdp_format": self.config.cdp_format,
            "css_viewport": f"{self.config.css_width}x{self.config.css_height}",
            "scale": self.config.scale,
            "capture_resolution": f"{fw}x{fh}",
            "target_fps": self.config.target_fps,
            "frames_received": self._stats["frames_received"],
            "frames_dropped": self._stats["frames_dropped"],
            "frames_throttled": self._stats.get("frames_throttled", 0),
            "ws_fallback_sent": self._stats["ws_fallback_sent"],
            "screencast_restarts": self._stats["screencast_restarts"],
            "queue_size": self._frame_queue.qsize(),
            "queue_max": self.config.max_queue_size,
            "webrtc_send_fps": sender.get("send_fps", 0),
            "webrtc_decode_ms": sender.get("decode_ms", 0),
            "webrtc_frames_sent": sender.get("sent_frames", 0),
            "webrtc_state": self._stats["webrtc_state"],
            "uptime_seconds": round(elapsed, 1),
            "actual_fps": round(self._stats["frames_received"] / max(elapsed, 1), 1),
        }

    def get_viewport_dimensions(self) -> Dict[str, int]:
        return {
            "width": self.config.css_width or self.config.capture_width,
            "height": self.config.css_height or self.config.capture_height,
            "frame_width": self.config.capture_width,
            "frame_height": self.config.capture_height,
            "scale": self.config.scale,
        }

    @property
    def is_active(self) -> bool:
        return self._is_streaming

    @property
    def webrtc_ready(self) -> bool:
        if not self._pc:
            return False
        return self._pc.connectionState in ("connected", "completed")


def create_webrtc_streamer(
    method: Optional[str] = None,
    config: Optional[WebRTCConfig] = None,
) -> WebRTCStreamer:
    """Factory function for super-sampled WebRTCStreamer."""
    if isinstance(config, dict):
        config = _normalize_webrtc_config_dict(config)
    if config is None:
        config = WebRTCConfig()
    if method:
        config.method = method
    return WebRTCStreamer(config)
