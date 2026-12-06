"""Chrome-native tab capture / direct-to-viewer WebRTC trial.

This module deliberately keeps the native capture lane separate from the
existing aiortc server-encoding pipeline.  Chrome captures the tab, Chrome's
WebRTC encoder encodes the resulting MediaStreamTrack, and an automation-
controlled controller tab sends that track directly to the viewer.  Python is
only signaling/control traffic.

The capture path is getDisplayMedia with Chromium's test switches:

    --auto-select-tab-capture-source-by-title=<sentinel>
    --allow-http-screen-capture

The target tab is temporarily renamed to the sentinel immediately before the
controller calls getDisplayMedia().  The title is restored as soon as Chrome
has accepted the capture source, so normal page titles are not modified for
the lifetime of the stream.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# A tab title cannot be set to this by the controller page.  Since each
# automation session gets its own Chrome instance/profile, matching this title
# uniquely identifies that session's content tab while the picker is open.
NATIVE_CAPTURE_TARGET_TITLE = "__fixi_native_capture_target_9d7f2c__"
NATIVE_CAPTURE_CONTROLLER_PATH = "/native-capture/controller"
NATIVE_CAPTURE_TEST_PATH = "/native-capture"
NATIVE_CAPTURE_WS_PATH = "/ws/native-capture"


def native_capture_enabled() -> bool:
    """Whether the native-capture trial is enabled for newly launched Chrome.

    It is on by default so an operator can exercise the isolated trial after
    pulling this branch.  Set NATIVE_CAPTURE=0 to remove the automation
    capture switches from Chrome launches.  Existing server WebRTC and WS
    fallback paths are unaffected either way.
    """
    raw = os.environ.get("NATIVE_CAPTURE")
    if raw is not None and raw.strip():
        return raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        from config import CONFIG
        return bool(getattr(CONFIG, "native_capture_enabled", True))
    except Exception:
        return True


def native_capture_chrome_args() -> list[str]:
    """Chromium switches required for automatic, promptless tab capture.

    The application serves the controller over the LAN HTTP endpoint on
    Windows.  ``--allow-http-screen-capture`` is therefore required for
    getDisplayMedia in that non-localhost origin; it is intentionally scoped
    to the automation browser, not the operator's own browser.
    """
    if not native_capture_enabled():
        return []
    return [
        f"--auto-select-tab-capture-source-by-title={NATIVE_CAPTURE_TARGET_TITLE}",
        "--enable-usermedia-screen-capturing",
        "--auto-accept-this-tab-capture",
        "--allow-http-screen-capture",
    ]


def new_native_capture_token() -> str:
    return secrets.token_urlsafe(24)


class NativeCaptureBridge:
    """Per-session signaling bridge between the viewer and controller tab."""

    def __init__(self, session_id: str, token: str) -> None:
        self.session_id = str(session_id)
        self.token = str(token)
        self.controller_ws: Any = None
        self.viewer_ws: Any = None
        self.controller_ready = asyncio.Event()
        self.capturing = False
        self.started_at: Optional[float] = None
        self.last_stats: Dict[str, Any] = {}
        self.last_error: str = ""
        self.last_options: Dict[str, Any] = {}
        # Identity of the content target currently captured. A reconnect can
        # reuse the live track only when the active tab is still the same.
        self.capture_target_id: Optional[str] = None
        self.ice_servers: list = []
        self._last_stats_log: float = 0.0
        self.lock = asyncio.Lock()

    async def attach_viewer(self, websocket: Any) -> None:
        async with self.lock:
            self.viewer_ws = websocket

    async def detach_viewer(self, websocket: Any) -> None:
        async with self.lock:
            if self.viewer_ws is websocket:
                self.viewer_ws = None

    async def attach_controller(self, websocket: Any) -> None:
        async with self.lock:
            self.controller_ws = websocket
            self.controller_ready.set()

    async def detach_controller(self, websocket: Any) -> None:
        async with self.lock:
            if self.controller_ws is websocket:
                self.controller_ws = None
                self.capturing = False
                self.controller_ready.clear()

    async def send_controller(self, payload: Dict[str, Any]) -> None:
        ws = self.controller_ws
        if ws is None:
            raise RuntimeError("native capture controller is not connected")
        await ws.send_json(payload)

    async def send_viewer(self, payload: Dict[str, Any]) -> None:
        ws = self.viewer_ws
        if ws is None:
            return
        try:
            await ws.send_json(payload)
        except Exception:
            # The primary /ws handler owns reconnect.  A stale viewer socket
            # must not break the controller's capture session.
            logger.debug("[NATIVE] viewer send failed", exc_info=True)

    def status(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "controller_connected": self.controller_ws is not None,
            "capturing": bool(self.capturing),
            "started_at": self.started_at,
            "last_stats": dict(self.last_stats or {}),
            "last_error": self.last_error,
        }


_BRIDGES: Dict[str, NativeCaptureBridge] = {}
_BRIDGES_LOCK = asyncio.Lock()


async def create_bridge(session_id: str, token: str) -> NativeCaptureBridge:
    async with _BRIDGES_LOCK:
        bridge = _BRIDGES.get(str(session_id))
        if bridge is None:
            bridge = NativeCaptureBridge(session_id, token)
            _BRIDGES[str(session_id)] = bridge
        return bridge


async def get_bridge(session_id: str) -> Optional[NativeCaptureBridge]:
    async with _BRIDGES_LOCK:
        return _BRIDGES.get(str(session_id))


async def drop_bridge(session_id: str) -> None:
    async with _BRIDGES_LOCK:
        _BRIDGES.pop(str(session_id), None)


def decode_cdp_evaluate_value(response: Any) -> Any:
    """Extract Runtime.evaluate's JSON value from Playwright and SB shapes.

    Both adapters return the protocol result object, which is normally
    ``{"result": <RemoteObject>, "exceptionDetails": ...}``.  Accept the raw
    ``{"result": {"result": <RemoteObject>}}`` envelope too, plus a bare
    RemoteObject, so a caller never has to know which CDP transport ran.
    """
    try:
        if not isinstance(response, dict):
            return response
        body = response
        # Raw protocol envelope: unwrap the outer {"result": ...} once.
        if (isinstance(body.get("result"), dict)
                and "result" in body["result"]
                and "exceptionDetails" not in body):
            body = body["result"]
        details = body.get("exceptionDetails") or {}
        if details:
            exc = details.get("exception") or {}
            return {
                "ok": False,
                "error": exc.get("description") or details.get("text")
                or "CDP evaluation error",
            }
        remote = body.get("result") if isinstance(body.get("result"), dict) else body
        if not isinstance(remote, dict):
            return remote
        if remote.get("subtype") == "error" or remote.get("type") == "error":
            return {
                "ok": False,
                "error": remote.get("description") or "CDP evaluation error",
            }
        if "value" in remote:
            return remote.get("value")
        if remote.get("description"):
            return {"ok": False, "error": remote.get("description")}
        return remote
    except Exception:
        return response


__all__ = [
    "NATIVE_CAPTURE_TARGET_TITLE",
    "NATIVE_CAPTURE_CONTROLLER_PATH",
    "NATIVE_CAPTURE_TEST_PATH",
    "NATIVE_CAPTURE_WS_PATH",
    "NativeCaptureBridge",
    "create_bridge",
    "decode_cdp_evaluate_value",
    "drop_bridge",
    "get_bridge",
    "native_capture_chrome_args",
    "native_capture_enabled",
    "new_native_capture_token",
]