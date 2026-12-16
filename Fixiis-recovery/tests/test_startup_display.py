#!/usr/bin/env python3
"""Browser startup: the display must exist before the driver is born.

The bug this pins:

  * the Playwright driver snapshots the environment when it starts and
    Chrome inherits that snapshot, so a driver born before the display
    exists launches a headed Chrome with no DISPLAY at all;
  * Chrome then dies with "Missing X server or $DISPLAY" and the retry
    loop burned its whole backoff (4s + 6s) before refusing the session;
  * every session started its own Playwright driver, leaking a Node
    process per visitor;
  * a DISPLAY that points at a dead X server was trusted, so the browser
    inherited a display it could never open.

Run: PYTHONPATH=. python tests/test_startup_display.py
"""
from __future__ import annotations

import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import browser_manager as bm

CHECKS = 0


def ok(cond, label):
    global CHECKS
    assert cond, label
    CHECKS += 1


def source(name):
    return (ROOT / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. A display is only "alive" when an X server really answers on it
# ---------------------------------------------------------------------------
ok(bm.display_is_alive("") is False, "an empty display is not alive")
ok(bm.display_is_alive(":98765") is False, "a display without a socket is not alive")
ok(bm.display_is_alive(":98765.0") is False, "a display with a socket but no server is not alive")

XDIR = "/tmp/.X11-unix"
if os.path.isdir(XDIR):
    # A leftover socket file from a killed Xvfb is NOT a display.
    stale = os.path.join(XDIR, "X98511")
    with open(stale, "w") as fh:
        fh.write("")
    try:
        ok(bm.display_is_alive(":98511") is False,
           "a stale socket without an X server is not alive")
    finally:
        try:
            os.unlink(stale)
        except OSError:
            pass

    # A socket with something listening IS a display.
    live = os.path.join(XDIR, "X98512")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(live)
    srv.listen(1)
    try:
        ok(bm.display_is_alive(":98512") is True,
           "a display with a live X server is alive")
    finally:
        srv.close()
        try:
            os.unlink(live)
        except OSError:
            pass
else:
    print("note: no /tmp/.X11-unix here, socket probes skipped")

# ---------------------------------------------------------------------------
# 2. The dead-display guard is wired into the places that used to trust it
# ---------------------------------------------------------------------------
bm_src = source("browser_manager.py")

platform_body = bm_src.split("class PlatformRuntime")[1].split("def resolve")[0]
ok("display_is_alive()" in platform_body,
   "PlatformRuntime checks the display instead of the environment")
ok("def get_display(self)" in bm_src and "display_is_alive(env_display)" in bm_src,
   "XvfbManager.get_display refuses to publish a dead display")
ok("if display_is_alive() or os.environ.get('WAYLAND_DISPLAY'):" in bm_src,
   "_ensure_xvfb_screen does not short-circuit on a dead DISPLAY")
ok("and not display_is_alive()" in bm_src,
   "is_linux_headless treats a dead DISPLAY as headless")

# ---------------------------------------------------------------------------
# 3. The display must exist BEFORE the Playwright driver starts
# ---------------------------------------------------------------------------
create_body = bm_src.split("async def create_browser(")[1].split("async def create_browser_simple(")[0]
ensure_at = create_body.index("await self._ensure_xvfb_screen()")
driver_at = create_body.index("await self._get_playwright()")
ok(ensure_at < driver_at,
   "create_browser ensures the display before it starts the driver")

simple_body = bm_src.split("async def create_browser_simple(")[1]
ensure_at = simple_body.index("await self._ensure_xvfb_screen()")
driver_at = simple_body.index("await self._get_playwright()")
ok(ensure_at < driver_at,
   "create_browser_simple ensures the display before it starts the driver")

# Chrome must never inherit the driver's stale environment snapshot.
ok("launch_kwargs['env'] = {**os.environ, **(launch_env or {})}" in bm_src,
   "Chrome always gets an explicit environment")
ok("if launch_env:" not in create_body.split("launch_kwargs['env']")[0][-400:],
   "the explicit environment is not conditional on a private display")

# ---------------------------------------------------------------------------
# 4. A deterministic failure must not burn the whole backoff
# ---------------------------------------------------------------------------
ok("wait_time = 0.5 if attempt == 1 else retry_delay * attempt" in bm_src,
   "the first retry is quick")
ok("await p.chromium.launch(headless=True)" not in bm_src,
   "the error path does not boot a throwaway browser")

# ---------------------------------------------------------------------------
# 5. One Playwright driver for the whole process, not one per session
# ---------------------------------------------------------------------------
ok("_SHARED_PLAYWRIGHT" in bm_src, "the driver is shared process-wide")
ok("self._playwright.stop()" not in bm_src and "await self._playwright.stop()" not in bm_src,
   "a shared driver is not stopped per session")

try:
    import playwright  # noqa: F401
    have_pw = True
except Exception:
    have_pw = False

if have_pw:
    async def _driver_is_shared():
        import config as cfg
        from gpu_manager import GPUManager
        gpu = GPUManager(cfg.CONFIG)
        first = bm.BrowserManager(cfg.CONFIG, gpu)
        second = bm.BrowserManager(cfg.CONFIG, gpu)
        a = await first._get_playwright()
        b = await second._get_playwright()
        return a is b

    shared = asyncio.run(_driver_is_shared())
    ok(shared, "two sessions share one Playwright driver")
else:
    print("note: playwright is not installed here, the shared-driver check is skipped")

# ---------------------------------------------------------------------------
# 6. A stale X socket must not burn a display number for ever
# ---------------------------------------------------------------------------
sb_src = source("sb_backend.py")
ok("if _display_in_use(f\":{display_num}\"):" in sb_src,
   "the SB display picker only skips displays with a live X server")
ok("if display_is_alive(f':{d}'):" in bm_src,
   "the shared Xvfb only skips displays with a live X server")

print("browser startup: %d checks passed" % CHECKS)
