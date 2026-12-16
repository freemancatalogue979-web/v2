#!/usr/bin/env python3
"""Pushed LPV pages keep their JavaScript and run it in the iframe.

User directive: LPV mode must NOT strip the JavaScript of the pushed (archive)
pages, and that JavaScript must execute inside the LPV iframe.

Pinned here (stdlib only — the sanitizer is lifted out of api.py and executed;
no fastapi needed):

  * the serve route `lpv_archive_html` has no script strip (the old
    `LPV_STRIP_SCRIPTS` regex is gone)
  * `_LPVSanitizer` / `_sanitize_lpv_html_with_base` keep <script> bodies,
    external <script src>, and inline handlers — and still drop sandbox,
    meta CSP and <base href>
  * `LPV.showPage` in client.html has no belt strip of the fetched HTML
  * the iframe's capture-phase listeners only observe an allowed event:
    the `capture()` reporter, the input handler, the blur handler and the
    submit-flush handler never preventDefault / stop propagation
  * the click ACTIONS path still cancels (an operator's mapping wins) and
    the click GUARD still cancels a blocked click on a locked page

    python3 tests/test_lpv_scripts_kept.py
"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
API = (ROOT / "api.py").read_text(encoding="utf-8", errors="replace")
CLIENT = (ROOT / "client.html").read_text(encoding="utf-8", errors="replace")
MINI = (ROOT / "mini-admin.html").read_text(encoding="utf-8", errors="replace")
ADMIN = (ROOT / "Admin.html").read_text(encoding="utf-8", errors="replace")


def _sanitizer_namespace():
    """Exec api.py's sanitizer block in isolation (no fastapi import)."""
    start = API.index("from html.parser import HTMLParser as _StdHTMLParser")
    end = API.index("# ==============================\n# LPV (Live Panel Version) — REST endpoints")
    ns = {
        "logger": types.SimpleNamespace(
            warning=lambda *a, **k: None, debug=lambda *a, **k: None,
        ),
        "Optional": Optional,
    }
    exec(API[start:end], ns)
    return ns


class ServerServesScriptsCase(unittest.TestCase):
    def test_the_serve_route_has_no_script_strip(self):
        at = API.index("async def lpv_archive_html")
        end = API.index("async def lpv_page_guard_get", at)
        body = API[at:end]
        self.assertNotIn("LPV_STRIP_SCRIPTS", body)
        self.assertNotIn("_re_strip", body)
        self.assertNotIn("sub(r\"<script", body)
        self.assertNotIn("sub('<script", body)

    def test_the_sanitizer_never_strips_scripts(self):
        start = API.index("class _LPVSanitizer(")
        end = API.index("def _sanitize_lpv_html_with_base", start)
        body = API[start:end]
        self.assertNotIn("_strip_script", body)
        # The parser must not have a script-dropping branch; scripts are raw
        # text it passes through verbatim.
        self.assertNotIn('tag_l == "script"', body)
        self.assertIn('_RAW_TEXT_TAGS = {"script"', body)

    def test_page_scripts_survive_the_sanitizer(self):
        ns = _sanitizer_namespace()
        sample = (
            "<!doctype html><html><head><title>t</title>"
            "<script>window.__ran = (window.__ran||0)+1;</script>"
            "<base href=\"https://example.com/\">"
            "<meta http-equiv=\"Content-Security-Policy\" content=\"script-src 'none'\">"
            "</head><body>"
            "<button onclick=\"window.clicked=1\">Go</button>"
            "<iframe sandbox=\"allow-scripts\" src=\"x.html\"></iframe>"
            "<script src=\"https://cdn.example.com/app.js\"></script>"
            "<script>document.body.dataset.ok = \"1\";</script>"
            "</body></html>"
        )
        out, base = ns["_sanitize_lpv_html_with_base"](sample)
        self.assertEqual(base, "https://example.com/")
        self.assertIn("window.__ran", out)
        self.assertIn('onclick="window.clicked=1"', out)
        self.assertIn("cdn.example.com/app.js", out)
        self.assertIn('document.body.dataset.ok = "1"', out)
        self.assertNotIn("sandbox=", out)
        self.assertNotIn("Content-Security-Policy", out)
        self.assertNotIn("<base", out)
        # Running it again changes nothing.
        again, _ = ns["_sanitize_lpv_html_with_base"](out)
        self.assertEqual(out, again)


class ClientKeepsScriptsCase(unittest.TestCase):
    def _show_page(self):
        at = CLIENT.index("async showPage(pageId, pageUrl, pageName, guard, actions, spinnerUrl)")
        end = CLIENT.index("renderPageSnapshot(", at)
        return CLIENT[at:end]

    def test_show_page_does_not_strip_scripts(self):
        body = self._show_page()
        self.assertNotIn("html.replace(/<script", body)
        self.assertNotIn("html.replace(/<script\\b", body)
        self.assertIn("new Blob([html]", body)
        self.assertIn("frame.setAttribute('data-lpv-frame', 'true')", body)

    def test_the_lpv_frame_is_not_sandboxed(self):
        body = self._show_page()
        frame_at = body.index("const frame = document.createElement('iframe')")
        load_at = body.index("frame.addEventListener('load'", frame_at)
        setup = body[frame_at:load_at]
        self.assertNotIn("sandbox", setup)

    def test_the_capture_reporter_only_observes(self):
        at = CLIENT.index("const capture = (eventName, ev) => {")
        end = CLIENT.index("innerDoc.addEventListener('click'", at)
        reporter = CLIENT[at:end]
        self.assertNotIn("preventDefault", reporter)
        self.assertNotIn("stopPropagation", reporter)
        self.assertNotIn("stopImmediatePropagation", reporter)
        self.assertIn("type: 'lpv_event'", reporter)

    def test_input_blur_and_submit_flush_do_not_cancel(self):
        blocks = [
            ("innerDoc.addEventListener('input'", "innerDoc.addEventListener('blur'"),
            ("innerDoc.addEventListener('blur'", "innerDoc.addEventListener('submit'"),
        ]
        for start_marker, end_marker in blocks:
            at = CLIENT.index(start_marker)
            end = CLIENT.index(end_marker, at + 1)
            body = CLIENT[at:end]
            self.assertNotIn("preventDefault", body, start_marker)
            self.assertNotIn("stopPropagation", body, start_marker)
            self.assertNotIn("stopImmediatePropagation", body, start_marker)

        first = CLIENT.index("innerDoc.addEventListener('submit'")
        second = CLIENT.index("innerDoc.addEventListener('submit'", first + 10)
        flush = CLIENT[second:second + 2500]
        self.assertNotIn("preventDefault", flush)
        self.assertNotIn("stopPropagation", flush)

    def test_an_allowed_click_is_not_cancelled(self):
        at = CLIENT.index("innerDoc.addEventListener('click'")
        end = CLIENT.index("innerDoc.addEventListener('submit'", at)
        handler = CLIENT[at:end]
        # The guard-blocked branch still swallows the event...
        guard_at = handler.index("if (!LPV.allows(ev && ev.target)) {")
        guard_block = handler[guard_at:handler.index("return;", guard_at)]
        self.assertIn("preventDefault", guard_block)
        self.assertIn("stopImmediatePropagation", guard_block)
        self.assertIn("_guardBlocked(ev && ev.target)", guard_block)
        # ...and the actions branch still cancels (the mapping wins)...
        act_at = handler.index("if (LPV.triggerAction(ev && ev.target)) {")
        act_block = handler[act_at:guard_at]
        self.assertIn("preventDefault", act_block)
        # ...but everything after the guard (the allowed path) does not.
        allowed = handler[handler.index("return;", guard_at) + len("return;"):]
        self.assertNotIn("preventDefault", allowed)
        self.assertNotIn("stopPropagation", allowed)
        self.assertNotIn("stopImmediatePropagation", allowed)
        self.assertIn("capture('click', ev);", allowed)
        # triggerAction is still consulted before the guard (pinned by
        # tests/test_page_actions.cjs too).
        self.assertLess(act_at, guard_at)


def _window_open_args(src):
    """The argument text of every ``window.open(...)`` call in a page."""
    import re
    return [m.group(1) for m in re.finditer(r"window\.open\(([^)]*)\)", src)]


class DocumentsStayInertCase(unittest.TestCase):
    """Keeping the scripts must not let a stored page run them on the panel.

    The visitor path is a blob iframe made by client.html (inherits the
    client page CSP, no sandbox); a direct DOCUMENT load of the archive URL
    is answered with a CSP ``sandbox`` that leaves scripts off.
    """

    def test_one_document_csp_is_sandboxed_without_scripts(self):
        at = API.index("_LPV_INERT_DOC_CSP = (")
        end = API.index(")\n", at)
        block = API[at:end]
        self.assertIn("sandbox allow-same-origin;", block)
        self.assertNotIn("allow-scripts", block)

    def test_every_raw_html_route_sends_it(self):
        for fn in (
            "async def lpv_archive_html",
            "async def lpv_archive_version_html",
            "async def lpv_domain_spinner_html",
            "async def lpv_workflow_redirect_html",
        ):
            at = API.index(fn)
            end = API.index("\n\n\n", at)
            body = API[at:end]
            self.assertIn(
                'response.headers["Content-Security-Policy"] = _LPV_INERT_DOC_CSP',
                body, fn,
            )
            self.assertNotIn("allow-scripts", body, fn)

    def test_middleware_keeps_a_route_csp(self):
        at = API.index("async def add_security_headers")
        end = API.index("elif request.url.path in (\"/\", \"/client.html\")", at)
        branch = API[at:end]
        # The /api/lpv/ branch fills in the default policy only when the
        # route did not ship one.
        self.assertIn('if not response.headers.get("content-security-policy"):', branch)
        self.assertLess(
            branch.index('if not response.headers.get("content-security-policy"):'),
            branch.index('response.headers["Content-Security-Policy"] = ('),
        )

    def test_visitor_frame_is_still_unsandboxed(self):
        # The CSP sandbox must never leak into the visitor path: showPage
        # renders a Blob iframe with no sandbox attribute (already pinned in
        # ClientKeepsScriptsCase) and client.html's CSP branch has no sandbox.
        at = API.index('elif request.url.path in ("/", "/client.html")')
        end = API.index('else:\n        response.headers["Content-Security-Policy"]', at)
        self.assertNotIn("sandbox", API[at:end])

    def test_no_panel_opens_the_archive_html_as_a_tab(self):
        # A top-level tab would run the captured scripts on the panel origin.
        for name, src in (("mini-admin.html", MINI), ("Admin.html", ADMIN), ("client.html", CLIENT)):
            for call in _window_open_args(src):
                self.assertNotRegex(
                    call.lower(), r"archive|/html|spinner\.html|redirect\.html",
                    f"{name}: window.open({call[:80]}) would run a stored page top-level",
                )
        # previews are sandboxed without allow-scripts
        self.assertIn('id="pvFrame" sandbox="allow-same-origin"', MINI)
        self.assertIn("no allow-scripts", MINI)
        # mini preview fetches with the operator's token and Blobs it
        at = MINI.index("function openPagePreview(")
        body = MINI[at:MINI.index("function showDrawer(", at)]
        self.assertIn("new Blob([html]", body)
        self.assertIn("URL.createObjectURL(blob)", body)
        self.assertIn("URL.revokeObjectURL(frame._blobUrl)", body)
        self.assertIn("Authorization", body)
        # Admin archive previews all keep the sandbox attribute
        self.assertIn('id="pcm-preview-iframe" src="about:blank" sandbox="allow-same-origin"', ADMIN)
        self.assertNotIn('sandbox="allow-scripts', ADMIN)
        self.assertNotIn('sandbox="allow-scripts', MINI)


if __name__ == "__main__":
    unittest.main(verbosity=2)
