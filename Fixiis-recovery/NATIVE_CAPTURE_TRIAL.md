# Chrome-native capture trial

This branch adds an **isolated** test lane for moving video capture/encoding out of
Python and into the Chrome instance that already renders the remote page.

## What it does

1. Chrome is launched with Chromium's automatic tab-source test switches:
   `--auto-select-tab-capture-source-by-title`,
   `--allow-http-screen-capture`, and
   `--enable-usermedia-screen-capturing`.
2. The server opens an internal controller tab and briefly renames the content
   tab to a private sentinel title.
3. The controller calls `getDisplayMedia()` under CDP `userGesture=true`; Chrome
   selects the content tab without showing a picker, then restores the title.
4. The controller adds the captured `MediaStreamTrack` directly to an
   `RTCPeerConnection`. Python relays SDP/ICE only — no screencast decode,
   OpenCV, Pillow, VP8 encode, or aiortc video work remains in the video path.
5. The test viewer reports Chrome's encoder implementation, codec, bitrate,
   presented FPS, frame-time p95/max, decode/drop counters, RTT, jitter,
   NACK/PLI/FIR, and actual capture dimensions.

`/client.html` now uses this lane by default: it sends `native_capture_start`
over its authenticated session socket, receives the direct Chrome track, and
automatically falls back to server WebRTC (then the existing WS-binary path)
if capture or the native peer fails. The isolated `/native-capture` viewer is
kept for A/B measurements. The native lane stops the server video pipeline only
while it is active; stopping it (or a failed start) restores the server
pipeline.

## Run it

1. Pull this branch and restart the server. **Existing Chrome processes do not
   get new launch switches** — close old browser sessions or restart the app
   before testing.
2. Confirm `NATIVE_CAPTURE=true` (the default). Set `NATIVE_CAPTURE=0` to omit
   the trial switches.
3. Open:

   `http://<server>:8446/native-capture`

4. Start with the mobile case: width `390`, height `844`, DPR `3`, then click
   **Connect native**. Also test desktop/1080p.
5. For a repeatable motion load, click **Motion** (the URL becomes
   `/native-capture/motion`) and reconnect. The page renders a moving
   full-window canvas at the client's CSS size and DPR.
6. Watch the stats overlay. `capture:` must match the Chrome surface (for
   example `1170x2532` at 390×844 CSS with DPR 3), and `encoder:` should name
   Chrome's encoder implementation. Move the mouse, scroll, type, and navigate
   to judge input latency while watching presented frame pacing.
7. Change width/height/DPR and click **Resize**. The native track should follow
   the new CSS viewport/surface without an ICE reconnect.
8. Compare against `http://<server>:8446/client.html` on the same machine.
   The production client should report `window.__FIXI_STREAM_LANE__ === 'chrome-native'`
   and expose `window.__FIXI_STREAM_STATS__` (presented FPS, frame-time
   p95/max, input-to-present, codec/encoder, bitrate, RTT, loss, and capture
   dimensions). `?native=0` forces the old server path for comparison.

## Notes / failure modes

- If the overlay says `getDisplayMedia is unavailable`, Chrome was launched
  without the trial switches or the controller was loaded outside the
  automation Chrome profile.
- If `getDisplayMedia` fails with a picker/selection error, the
  `--auto-select-tab-capture-source-by-title` switch did not reach Chrome.
  Check the server log for `[NATIVE-CAPTURE]` and launch a fresh session.
- The target tab is activated again after capture starts. The controller tab
  is intentionally ignored by the session's tab switch/input targeting logic.
- Opening/activating another content tab re-acquires capture for that tab.
- If the controller socket drops, the session reconnects and re-acquires the
  track. If the viewer disconnects, the capture can survive for a fast
  reconnect.
- The sentinel title is restored immediately after Chrome accepts the source;
  it is not kept for the lifetime of the stream.
- Encoder policy is tunable from the test URL for A/B runs, e.g.
  `?hint=motion&degradation=maintain-framerate&fps=60` or
  `?codec=H264&bitrate=16000000`. Compare presented FPS and p95 frame time,
  not just the encoded counter.
