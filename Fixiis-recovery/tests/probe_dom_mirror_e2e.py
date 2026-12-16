#!/usr/bin/env python3
"""End-to-end check of the DOM mirror after the video strip.

  A. the server ships a full_document for a visitor session (real Chrome,
     real dom_capture, real SingleFile library capture);
  B. the client renders that full_document on the DOM surface (real Chrome,
     real client.html, a stubbed socket);
  C. the admin's CDP screencast mechanics still work (real Page.startScreencast).

Run: cd Fixiis-recovery && python3 /workspace/audit/e2e_dom_mirror.py
"""
import asyncio
import json
import os
import sys
import tempfile
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ['SINGLEFILE_CAPTURE_MODE'] = 'library'
os.environ.setdefault('ENABLE_LIVE_LIBRARY', '1')
os.environ.setdefault('ENABLE_EXTENSION_CAPTURE', '1')

from playwright.async_api import async_playwright  # noqa: E402

RESULTS = []


def ok(cond, label):
    RESULTS.append((bool(cond), label))
    print(('PASS  ' if cond else 'FAIL  ') + label)


class FakeWS:
    """Records what the capture ships to the visitor."""

    def __init__(self):
        self.frames = []

    async def send_text(self, text):
        self.frames.append(text)

    async def send_json(self, obj):
        self.frames.append(json.dumps(obj))


async def part_a(page):
    print('\n--- A. server ships a full_document ---')
    import dom_capture
    marker = 'DOM-MIRROR-E2E-7731'
    html = ('<!doctype html><html><head><title>E2E page</title></head>'
            '<body><h1 id="hdr">' + marker + '</h1>'
            '<p>second paragraph</p></body></html>')
    tmp = pathlib.Path(tempfile.mkdtemp()) / 'e2e.html'
    tmp.write_text(html, encoding='utf-8')
    await page.goto('file://' + str(tmp))
    await page.wait_for_timeout(300)

    ws = FakeWS()
    capture = dom_capture.DOMCaptureSession(page, websocket=ws, client_id='e2e')
    url = await capture.send_page(reason='initial_connect', force=True)
    ok(bool(url), 'the capture completed and returned the URL (%r)' % (url,))

    docs = []
    for raw in ws.frames:
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        if payload.get('type') == 'full_document':
            docs.append(payload)
    ok(bool(docs), 'a full_document frame was shipped (frames=%d)' % len(ws.frames))
    if docs:
        body = docs[0].get('html') or ''
        ok(marker in body, 'the full_document carries the page HTML')
        ok(docs[0].get('url'), 'the full_document carries the URL')
    await capture.shutdown()


async def part_b(browser):
    print('\n--- B. the client renders the DOM surface ---')
    marker = 'CLIENT-MIRROR-E2E-4242'
    page = await browser.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    await page.add_init_script("""
        (() => {
          const SENT = [];
          class FakeWS {
            constructor(url) {
              this.url = url; this.readyState = 1; this.sent = SENT;
              FakeWS.last = this;
              setTimeout(() => { try { this.onopen && this.onopen({}); } catch (e) {} }, 0);
            }
            send(d) { try { this.sent.push(d); } catch (e) {} }
            close() { this.readyState = 3; try { this.onclose && this.onclose({}); } catch (e) {} }
          }
          window.WebSocket = FakeWS;
          window.__push = (obj) => {
            const ws = FakeWS.last;
            if (ws && ws.onmessage) ws.onmessage({ data: JSON.stringify(obj) });
          };
        })();
    """)
    await page.goto('file://' + str(ROOT / 'client.html'))
    await page.wait_for_timeout(1200)
    await page.evaluate("""(marker) => {
        window.__push({
            type: 'full_document',
            title: 'E2E mirrored site',
            url: 'https://e2e.invalid/page',
            html: '<!doctype html><html><head><title>E2E mirrored site</title></head>'
                + '<body><h1 id="hdr">' + marker + '</h1></body></html>'
        });
    }""", marker)
    await page.wait_for_timeout(1500)

    info = await page.evaluate("""() => {
        const frames = document.querySelectorAll('#pageContainer iframe');
        let text = '';
        for (const f of frames) {
            try {
                const d = f.contentDocument;
                if (d && d.body) text += ' ' + (d.body.innerText || d.body.textContent || '');
            } catch (e) { text += ' [cross-origin]'; }
        }
        return { frames: frames.length, text: text,
                 title: document.title,
                 visible: (() => {
                     const sc = document.getElementById('streamContainer');
                     return sc ? sc.className : 'missing';
                 })() };
    }""")
    ok(info['frames'] >= 1, 'the client built a mirror frame (%d)' % info['frames'])
    ok(marker in info['text'], 'the mirrored document is on screen')
    ok('E2E mirrored site' in info['title'], 'the tab took the captured title (%r)' % info['title'])
    ok('stream-container' in info['visible'], 'the DOM surface is the visible one (%r)' % info['visible'])
    if errors:
        print('      client page errors: %s' % errors[:3])
    await page.close()


async def part_c(page):
    print('\n--- C. the admin CDP screencast still works ---')
    cdp = await page.context.new_cdp_session(page)
    frames = []

    # Playwright delivers the CDP PARAMS straight to the handler, which is
    # exactly the shape api.py's _on_frame expects.
    def on_event(frame_data):
        frames.append(frame_data)

    cdp.on('Page.screencastFrame', on_event)
    await cdp.send('Page.startScreencast', {
        'format': 'jpeg', 'quality': 80, 'maxWidth': 640, 'maxHeight': 400,
        'everyNthFrame': 1,
    })
    await page.wait_for_timeout(1200)
    await cdp.send('Page.stopScreencast')
    ok(bool(frames), 'Chrome delivered screencast frames (%d)' % len(frames))
    if frames:
        data = frames[0].get('data', '')
        ok(bool(data), 'the frame carries JPEG bytes (%d chars)' % len(data))
        ok(data.startswith('/9j/'), 'and it really is a JPEG')
    await cdp.detach()


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=['--no-sandbox', '--disable-dev-shm-usage',
                  '--disable-gpu', '--allow-file-access-from-files'],
        )
        page = await browser.new_page()
        await part_a(page)
        await part_c(page)
        await part_b(browser)
        await browser.close()
    passed = sum(1 for good, _ in RESULTS if good)
    print('\ne2e: %d/%d checks passed' % (passed, len(RESULTS)))
    return 0 if passed == len(RESULTS) else 1


sys.exit(asyncio.run(main()))
