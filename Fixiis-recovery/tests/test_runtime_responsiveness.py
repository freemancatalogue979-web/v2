"""Regression checks for stale-target input latency and frame-loop stalls.

The Windows symptom was hundreds of ChromeDriver ``target window already
closed`` warnings while the mirror felt slow.  These tests pin the fixes:
one live page per renderer, dead-target input backoff, hover input that does
not round-trip through ChromeDriver, coalesced repaint captures, off-loop JPEG
decode, and a working Telegram navigation notifier.

Run: PYTHONPATH=. python tests/test_runtime_responsiveness.py
"""
from __future__ import annotations

import asyncio
import base64
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
CHECKS = 0


def ok(cond, label):
    global CHECKS
    assert cond, label
    CHECKS += 1


from sb_backend import SBContext, SBHandle, _Mouse
from session import NeoStreamingSession
from webrtc_stream import (
    AIORTC_AVAILABLE,
    CDPVideoTrack,
    WebRTCConfig,
    WebRTCStreamer,
)


# ---------------------------------------------------------------------------
# 1. Native target cache: one validation per gesture, dead-target backoff
# ---------------------------------------------------------------------------
class _SwitchTo:
    def __init__(self, driver):
        self.driver = driver

    def window(self, handle):
        self.driver.switch_calls.append(handle)
        if self.driver.fail_switch:
            raise RuntimeError(
                "no such window: target window already closed "
                "(web view not found)"
            )
        self.driver.current_window_handle = handle


class _Driver:
    def __init__(self, handles, current):
        self._handles = list(handles)
        self.current_window_handle = current
        self.switch_to = _SwitchTo(self)
        self.switch_calls = []
        self.fail_switch = False
        self.handle_reads = 0

    @property
    def window_handles(self):
        self.handle_reads += 1
        return list(self._handles)


def _native_handle(driver):
    handle = SBHandle.__new__(SBHandle)
    handle.driver = driver
    handle._target_window_handles = {}
    handle._current_native_target_id = None
    handle._native_target_validated_at = 0.0
    handle._native_target_retry_after = {}
    return handle


drv = _Driver(["CDwindow-T1"], "CDwindow-T1")
handle = _native_handle(drv)
ok(handle._switch_to_target_sync("T1") is True, "first native target switch succeeds")
ok(drv.handle_reads == 1, "first switch reads ChromeDriver's window list")
ok(handle._switch_to_target_sync("T1") is True, "second switch in a gesture succeeds")
ok(drv.handle_reads == 1, "hot-path switch reuses the just-validated target")

handle.invalidate_target("T1")
drv._handles = ["CDwindow-T1"]
drv.current_window_handle = "CDwindow-other"
drv.fail_switch = True
ok(handle._switch_to_target_sync("T1") is False, "closed target is rejected")
reads_after_failure = drv.handle_reads
switches_after_failure = len(drv.switch_calls)
ok(handle._switch_to_target_sync("T1") is False, "closed target backs off")
ok(drv.handle_reads == reads_after_failure, "backoff does not re-query ChromeDriver")
ok(len(drv.switch_calls) == switches_after_failure, "backoff does not retry the bad switch")
ok(handle._native_target_retry_after["T1"] > 0, "dead target has a retry deadline")
ok("T1" in handle._dead_native_targets,
   "closed target is tombstoned instead of retried forever")
reads_after_failure = drv.handle_reads
ok(handle._switch_to_target_sync("T1") is False, "tombstoned target is rejected")
ok(drv.handle_reads == reads_after_failure,
   "tombstoned target never asks ChromeDriver for handles again")

# ---------------------------------------------------------------------------
# 1b. SB new_page owns its target until attach finishes (no duplicate SBPage)
# ---------------------------------------------------------------------------
class _RaceSession:
    async def send(self, *args, **kwargs):
        return {}


class _RaceBrowser:
    def __init__(self, ctx):
        self.ctx = ctx
        self.attach_calls = 0
        self._client = self

    async def send(self, method, params=None, **kwargs):
        if method == "Target.createTarget":
            # Deliver the lifecycle event in the old race window: after the
            # create request is in flight but before attach has completed.
            asyncio.get_running_loop().create_task(
                self.ctx._on_target_created("TARGET-RACE", None)
            )
            await asyncio.sleep(0)
            return {"targetId": "TARGET-RACE"}
        return {}

    async def _attach_page(self, target_id, ctx, opener_id=None):
        self.attach_calls += 1
        page = SimpleNamespace(
            _target_id=target_id,
            _session=_RaceSession(),
            is_closed=lambda: False,
        )
        ctx.pages.append(page)
        return page


async def _race_new_page():
    ctx = SBContext.__new__(SBContext)
    ctx.pages = []
    ctx._startup_page_ids = []
    ctx._attaching_page_ids = set()
    ctx._creating_page_requests = 0
    ctx._listeners = {}
    browser = _RaceBrowser(ctx)
    ctx._browser = browser
    page = await ctx.new_page()
    return page, browser.attach_calls, len(ctx.pages), ctx._creating_page_requests


race_page, race_attaches, race_pages, race_counter = asyncio.run(_race_new_page())
ok(race_page._target_id == "TARGET-RACE", "new_page returns the explicitly attached target")
ok(race_attaches == 1, "targetCreated race does not attach the same target twice")
ok(race_pages == 1, "targetCreated race leaves one SBPage in the context")
ok(race_counter == 0, "the new-page request guard is always released")


# ---------------------------------------------------------------------------
# 2. Session page identity: duplicates and closed pages cannot steal input
# ---------------------------------------------------------------------------
class _Page:
    def __init__(self, target_id, closed=False):
        self._target_id = target_id
        self._closed = closed
        self.url = "https://example.test/"
        self.close_called = False
        self._listeners = {}

    def is_closed(self):
        return self._closed

    def on(self, event, callback):
        self._listeners.setdefault(event, []).append(callback)

    async def close(self):
        self.close_called = True
        self._closed = True


session = NeoStreamingSession.__new__(NeoStreamingSession)
session.pages = {"page-1": _Page("TARGET-1")}
session.active_page_id = "page-1"
session._input_handoff_logged = False
setup_calls = []
switch_calls = []


async def _setup_keyboard(page):
    setup_calls.append(page)


async def _switch(page_id):
    switch_calls.append(page_id)
    return True


session._setup_page_keyboard_detection = _setup_keyboard
session._safe_switch_to_tab = _switch
duplicate = _Page("TARGET-1")
asyncio.run(session._handle_new_page(duplicate))
ok(list(session.pages) == ["page-1"], "same-target lifecycle event is not a second tab")
ok(session.pages["page-1"].close_called is False, "duplicate event never closes its own live target")
ok(not setup_calls and not switch_calls, "duplicate event does no keyboard/switch work")

closed = _Page("TARGET-OLD", closed=True)
live = _Page("TARGET-LIVE")
session.pages = {"old": closed, "live": live}
session.active_page_id = "old"
ok(session.get_active_page() is live, "stale active page falls through to the live tab")
ok(session.active_page_id == "live", "liveness lookup repairs the active page id")
ok("old" not in session.pages, "closed active page is removed from tracking")


class _DyingPage(_Page):
    async def bring_to_front(self):
        self._closed = True


session2 = NeoStreamingSession.__new__(NeoStreamingSession)
session2.pages = {"dying": _DyingPage("TARGET-DYING")}
session2.active_page_id = None
session2.dom_capture = None
ok(asyncio.run(session2._safe_switch_to_tab("dying")) is False,
   "a page that dies during bring_to_front is never promoted")
ok(session2.active_page_id is None, "dead-during-switch page stays inactive")

# The initial page must be watched too.  This was the leak behind repeated
# W3C "target already closed" warnings: only popup pages were subscribed.
session3 = NeoStreamingSession.__new__(NeoStreamingSession)
initial_page = _Page("TARGET-INITIAL")
session3.pages = {"initial": initial_page}
session3.active_page_id = "initial"
session3.page = initial_page
session3._page_close_watched = set()
session3._watch_page_close("initial", initial_page)
session3._watch_page_close("initial", initial_page)
ok(len(initial_page._listeners.get("close", [])) == 1,
   "initial page close listener is installed exactly once")
initial_page._closed = True
initial_page._listeners["close"][0](initial_page)
ok(session3.pages == {}, "initial page close removes the dead target")
ok(session3.active_page_id is None, "initial page close clears active id")
ok(session3.get_active_page() is None, "initial page close leaves no input target")

# ---------------------------------------------------------------------------
# 3. Hover input is direct CDP; drags retain the trusted W3C path
# ---------------------------------------------------------------------------
class _CDPSession:
    def __init__(self):
        self.calls = []

    async def send(self, method, params):
        self.calls.append((method, params))
        return {}


class _Native:
    def __init__(self):
        self.moves = 0

    async def native_pointer_action(self, *args, **kwargs):
        self.moves += 1
        return True


class _MousePage:
    def __init__(self):
        self._session = _CDPSession()
        self._handle = _Native()
        self._ctx = SimpleNamespace(_handle=self._handle)
        self._target_id = "TARGET-MOUSE"


mouse_page = _MousePage()
mouse = _Mouse(mouse_page)
asyncio.run(mouse.move(10, 20))
ok(len(mouse_page._session.calls) == 1, "plain hover uses the CDP fast path")
ok(mouse_page._handle.moves == 0, "plain hover avoids a ChromeDriver round-trip")
mouse._buttons = 1
asyncio.run(mouse.move(11, 21))
ok(mouse_page._handle.moves == 1, "drag movement stays on trusted W3C input")

# ---------------------------------------------------------------------------
# 4. Repaint nudges and still captures are coalesced
# ---------------------------------------------------------------------------
async def _exercise_nudges():
    streamer = WebRTCStreamer.__new__(WebRTCStreamer)
    streamer._is_streaming = True
    streamer._stats = {"frames_received": 0}
    streamer._nudge_task = None
    calls = []

    async def fake_capture():
        calls.append(1)
        await asyncio.sleep(0.01)
        return b"frame"

    streamer.capture_still = fake_capture
    await asyncio.gather(*(streamer.nudge_repaint() for _ in range(25)))
    return len(calls)


ok(asyncio.run(_exercise_nudges()) == 1, "25 input nudges share one repaint capture")


class _StillCDP:
    def __init__(self):
        self.calls = 0

    async def send(self, method, params):
        self.calls += 1
        await asyncio.sleep(0.02)
        return {"data": base64.b64encode(b"\xff\xd8\xff\xd9").decode()}


async def _exercise_still_lock():
    streamer = WebRTCStreamer.__new__(WebRTCStreamer)
    streamer._cdp_client = _StillCDP()
    streamer._is_streaming = True
    streamer._capture_still_lock = asyncio.Lock()
    streamer.config = WebRTCConfig(
        css_width=10, css_height=10, scale=1, cdp_format="jpeg", cdp_quality=92,
    )
    ingested = []
    streamer._ingest_raw_frame = lambda raw, fmt=None: ingested.append((raw, fmt))
    first, second = await asyncio.gather(
        streamer.capture_still(), streamer.capture_still(),
    )
    return streamer._cdp_client.calls, len(ingested), first, second


still_calls, ingest_calls, first, second = asyncio.run(_exercise_still_lock())
ok(still_calls == 1, "overlapping still requests issue one CDP screenshot")
ok(ingest_calls == 1, "the coalesced still is ingested once")
ok((first is None) != (second is None), "one caller gets the frame, the other joins/declines")

# ---------------------------------------------------------------------------
# 5. Decode runs off the event-loop thread
# ---------------------------------------------------------------------------
async def _exercise_decode_offload():
    track = CDPVideoTrack(asyncio.Queue(), framerate=30)
    main_thread = threading.get_ident()
    seen = {}

    def fake_decode(data):
        seen["thread"] = threading.get_ident()
        seen["data"] = data
        return "decoded"

    track._decode_to_video_frame = fake_decode
    result = await track._decode_frame_async(b"jpeg")
    track.stop()
    return main_thread, seen, result


main_thread, seen, result = asyncio.run(_exercise_decode_offload())
ok(result == "decoded", "offloaded decoder returns its frame")
ok(seen.get("data") == b"jpeg", "offloaded decoder receives the compressed frame")
ok(seen.get("thread") != main_thread, "JPEG decode does not block the asyncio thread")

if AIORTC_AVAILABLE:
    import io
    from PIL import Image

    async def _real_decode():
        image = Image.new("RGB", (1173, 2535), (20, 40, 60))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=90)
        track = CDPVideoTrack(
            asyncio.Queue(), framerate=30,
            initial_frame_bytes=buf.getvalue(),
            fallback_size=(1174, 2536),
        )
        frame = await asyncio.wait_for(track.recv(), timeout=4)
        track.stop()
        return frame.width, frame.height

    ok(asyncio.run(_real_decode()) == (1174, 2536),
       "real VP8 track decodes an odd 3x JPEG to an even frame off-loop")

# ---------------------------------------------------------------------------
# 6. Sustainable capture cadence: high-DPR surfaces start below 60 fps and
#    adaptive updates reach both capture throttling and the VP8 sender.
# ---------------------------------------------------------------------------
from config import CONFIG

fps_session = NeoStreamingSession.__new__(NeoStreamingSession)
fps_session.config = CONFIG
fps_session.is_mobile = False
fps_session._fps_min = 24
fps_session._fps_max = 60
ok(fps_session._initial_stream_fps(1280, 720) == 60,
   "small surfaces may start at 60 fps")
ok(fps_session._initial_stream_fps(2560, 1440) == 45,
   "medium high-DPR surfaces start at a sustainable 45 fps")
ok(fps_session._initial_stream_fps(3840, 2160) == 30,
   "4K-class software VP8 surfaces start at 30 fps")
fps_session.is_mobile = True
ok(fps_session._initial_stream_fps(1170, 2532) == 30,
   "mobile sessions stay at or below 30 fps")


class _AdaptiveStreamer:
    def __init__(self):
        self.is_active = True
        self.config = SimpleNamespace(target_fps=60)
        self._video_track = SimpleNamespace(framerate=60)
        self.set_calls = []

    def set_target_fps(self, fps):
        self.set_calls.append(fps)
        self.config.target_fps = fps
        self._video_track.framerate = fps


fps_session._streamer = _AdaptiveStreamer()
asyncio.run(fps_session._update_stream_fps(30))
ok(fps_session._streamer.set_calls == [30], "adaptive FPS calls the streamer setter")
ok(fps_session._streamer.config.target_fps == 30, "adaptive FPS updates capture config")
ok(fps_session._streamer._video_track.framerate == 30,
   "adaptive FPS updates the live VP8 track pacer")

stream = WebRTCStreamer(WebRTCConfig(target_fps=60))
stream._video_track = SimpleNamespace(framerate=60)
stream._next_capture_accept_at = 123.0
stream.set_target_fps(30)
ok(stream.config.target_fps == 30 and stream._video_track.framerate == 30,
   "streamer setter keeps capture and encoder pacers in sync")
ok(stream._next_capture_accept_at == 0.0,
   "a rate change starts a fresh capture cadence")

throttle_stream = WebRTCStreamer(WebRTCConfig(target_fps=30))
throttle_stream._screencast_running = False
throttle_stream._cdp_client = None
throttle_stream._stats["frames_throttled"] = 0
accepted = []
throttle_stream._ingest_raw_frame = lambda raw, fmt=None: accepted.append(raw)
for i in range(60):
    with patch("webrtc_stream.time.monotonic", return_value=1.0 + i / 60.0):
        throttle_stream._on_screencast_frame({
            "data": base64.b64encode(b"frame").decode(),
            "sessionId": "s",
        })
ok(len(accepted) == 30,
   "60 Hz compositor input is throttled to a 30 fps encode cadence")
ok(throttle_stream._stats["frames_throttled"] == 30,
   "surplus compositor frames are counted, not decoded")

throttle45 = WebRTCStreamer(WebRTCConfig(target_fps=45))
throttle45._screencast_running = False
throttle45._cdp_client = None
accepted45 = []
throttle45._ingest_raw_frame = lambda raw, fmt=None: accepted45.append(raw)
for i in range(60):
    with patch("webrtc_stream.time.monotonic", return_value=1.0 + i / 60.0):
        throttle45._on_screencast_frame({
            "data": base64.b64encode(b"frame").decode(),
            "sessionId": "s",
        })
ok(len(accepted45) == 45,
   "phase-carried throttling does not round a 45 fps target down to 30")

track = CDPVideoTrack(asyncio.Queue(), framerate=60)
sender_stats = track.sender_stats()
ok(sender_stats == {"send_fps": 0.0, "decode_ms": 0.0, "sent_frames": 0},
   "sender timing starts clean and is available to the adaptive monitor")
track.stop()

# ---------------------------------------------------------------------------
# 7. Telegram navigation uses telegram_bot's real API, never main's missing symbol
# ---------------------------------------------------------------------------
from config import CONFIG

sent = []
fake_telegram = types.ModuleType("telegram_bot")


async def fake_send(message, config):
    sent.append((message, config))
    return True


fake_telegram.send_telegram_notification = fake_send
notify_session = NeoStreamingSession.__new__(NeoStreamingSession)
notify_session.current_url = "https://old.example/"
notify_session.user_id = "user-1234567890"
with patch.dict(sys.modules, {"telegram_bot": fake_telegram}), \
        patch.object(CONFIG, "telegram_enabled", True), \
        patch.object(CONFIG, "telegram_notify_on_navigation", True):
    asyncio.run(notify_session._send_navigation_notification("https://new.example/path"))
ok(len(sent) == 1, "navigation notification is delivered through telegram_bot")
ok(sent[0][1] is CONFIG, "telegram_bot receives the live CONFIG object")
ok("new.example" in sent[0][0], "notification contains the destination domain")

session_source = (ROOT / "session.py").read_text(encoding="utf-8")
ok("from main import send_telegram_notification" not in session_source,
   "navigation no longer imports the nonexistent main.py symbol")
ok("from telegram_bot import send_telegram_notification" in session_source,
   "navigation uses telegram_bot directly")

print("runtime responsiveness: %d checks passed" % CHECKS)
