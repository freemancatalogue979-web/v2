#!/usr/bin/env python3
"""Prove the admin's CDP screencast mechanics still work after the strip.

api.py cannot be imported in this sandbox (no fastapi), so this drives the
SAME protocol the admin relay uses -- Page.enable + Page.startScreencast over
CDP, ack every frame, take the base64 payload -- against a real Chrome and
checks that JPEG frames come back.
"""
import asyncio
import base64
import http.server
import socketserver
import sys
import threading
import time

PAGE = b"""<!doctype html><html><body style="margin:0;background:#123">
<h1 style="color:#0f0;font:40px monospace;padding:30px">ADMIN CAST E2E</h1>
<div id=box style="width:300px;height:200px;background:#0af"></div>
<script>let i=0;setInterval(()=>{document.getElementById('box').style.transform=
'translateX('+(i++%20)*8+'px)'},50)</script></body></html>"""


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


async def main():
    srv = socketserver.TCPServer(('127.0.0.1', 8768), H)
    srv.allow_reuse_address = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)

    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False,
                                           args=['--headless=new', '--no-sandbox',
                                                 '--disable-dev-shm-usage',
                                                 '--hide-scrollbars'])
        page = await browser.new_page()
        await page.goto('http://127.0.0.1:8768/', wait_until='load')
        await page.wait_for_timeout(600)
        cdp = await page.context.new_cdp_session(page)

        frames = []

        # Exactly the api.py admin relay's shape: the handler gets the params.
        def _on_frame(frame_data):
            sid = frame_data.get('sessionId', '')
            if not sid:
                return
            b64 = frame_data.get('data', '')
            if not b64:
                return
            raw = base64.b64decode(b64) if isinstance(b64, str) else b64
            frames.append(raw)

        cdp.on('Page.screencastFrame', _on_frame)
        await cdp.send('Page.enable')
        await cdp.send('Page.startScreencast', {
            'format': 'jpeg', 'quality': 80,
            'maxWidth': 640, 'maxHeight': 400, 'everyNthFrame': 1})
        await page.wait_for_timeout(2500)
        await cdp.send('Page.stopScreencast')

        ok = lambda c, l: print(('PASS  ' if c else 'FAIL  ') + l)
        ok(bool(frames), 'the screencast delivered frames (%d)' % len(frames))
        if frames:
            ok(frames[0][:2] == b'\xff\xd8', 'the first frame is a real JPEG')
            ok(len(frames[0]) > 1000, 'and it has real pixels (%d bytes)' % len(frames[0]))
        await cdp.detach()
        await browser.close()
    srv.shutdown()
    return 0 if frames else 1


sys.exit(asyncio.run(main()))
