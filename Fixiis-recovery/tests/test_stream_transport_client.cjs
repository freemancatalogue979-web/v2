// Browser-side checks for the super-sampled CDP/WebRTC stream transport.
//
// The client is a large single-file app, so this suite extracts the pure
// transport helpers and runs them against tiny browser doubles. It covers
// the wire format, codec preference, DPR surface sizing, input mapping,
// keyboard-safe viewport updates, and SDP offer/ICE signaling.
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'client.html'), 'utf8');
let checks = 0;
function ok(value, label) {
  assert.ok(value, label);
  checks++;
}
function eq(actual, expected, label) {
  // Functions are evaluated in a vm realm; compare structurally rather
  // than by the realm-local Object prototype.
  if (actual && expected && typeof actual === 'object' && typeof expected === 'object') {
    assert.equal(JSON.stringify(actual), JSON.stringify(expected), label);
  } else {
    assert.equal(actual, expected, label);
  }
  checks++;
}

function extractFunction(name) {
  let start = html.indexOf('function ' + name + '(');
  assert.notStrictEqual(start, -1, 'missing function ' + name);
  if (html.slice(Math.max(0, start - 6), start) === 'async ') start -= 6;
  const brace = html.indexOf('{', start);
  let depth = 0;
  for (let i = brace; i < html.length; i++) {
    if (html[i] === '{') depth++;
    else if (html[i] === '}') {
      depth--;
      if (depth === 0) return html.slice(start, i + 1);
    }
  }
  throw new Error('unclosed function ' + name);
}

function loadFunctions(names, extra) {
  const context = Object.assign({}, extra || {});
  const source = names.map(extractFunction).join('\n') + '\n' +
    names.map((name) => `this.${name} = ${name};`).join('\n');
  vm.runInNewContext(source, context, { filename: 'client-transport-functions.js' });
  return context;
}

function sscf(payload, width, height, fmt, scale) {
  const b = Buffer.alloc(12 + payload.length);
  b.write('SSCF', 0, 4, 'ascii');
  b.writeUInt16BE(width, 4);
  b.writeUInt16BE(height, 6);
  b.writeUInt8(fmt, 8);
  b.writeUInt8(scale, 9);
  payload.copy(b, 12);
  return b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength);
}

// ---- SSCF framing -------------------------------------------------------
{
  const f = loadFunctions(['parseSscfFrame']);
  const packet = f.parseSscfFrame(sscf(Buffer.from([0xff, 0xd8, 0xff, 0xd9]), 1173, 2536, 0, 3));
  ok(packet, 'an SSCF packet is recognized');
  eq([packet.width, packet.height, packet.fmt, packet.scale],
    [1173, 2536, 0, 3], 'the physical 3x geometry survives the wire header');
  eq(Array.from(new Uint8Array(packet.payload)), [0xff, 0xd8, 0xff, 0xd9],
    'the JPEG payload is untouched');
  const png = f.parseSscfFrame(sscf(Buffer.from('x'), 1170, 2532, 1, 3));
  ok(png && png.fmt === 1, 'PNG format code is preserved');
  const webp = f.parseSscfFrame(sscf(Buffer.from('x'), 1170, 2532, 2, 2));
  ok(webp && webp.fmt === 2, 'WebP format code is preserved');
  eq(f.parseSscfFrame(new ArrayBuffer(8)), null, 'short packets are rejected');
  const bad = Buffer.from(sscf(Buffer.from('x'), 1, 1, 0, 3));
  bad.write('NOPE', 0, 4, 'ascii');
  eq(f.parseSscfFrame(bad.buffer.slice(bad.byteOffset, bad.byteOffset + 12)), null,
    'the old binary formats cannot be mistaken for SSCF');
}

// ---- Codec preference ---------------------------------------------------
{
  const f = loadFunctions(['preferVp8VideoCodecs']);
  const codecs = [
    { mimeType: 'video/VP9' }, { mimeType: 'video/rtx', sdpFmtpLine: 'apt=98' },
    { mimeType: 'video/H264' }, { mimeType: 'video/rtx', sdpFmtpLine: 'apt=102' },
    { mimeType: 'video/VP8' }, { mimeType: 'video/rtx', sdpFmtpLine: 'apt=96' },
    { mimeType: 'video/red' }, { mimeType: 'video/ulpfec' },
  ];
  const ordered = f.preferVp8VideoCodecs(codecs);
  eq(ordered.length, codecs.length, 'every offered codec is kept exactly once');
  eq(ordered[0].mimeType, 'video/VP8', 'VP8 is the first preference');
  eq(ordered[1].mimeType, 'video/rtx', 'VP8 RTX immediately follows VP8');
  eq(ordered[1].sdpFmtpLine, 'apt=96', 'the VP8 repair codec is the one kept next to it');
  eq(ordered[2].mimeType, 'video/VP9', 'VP9 comes next');
  eq(new Set(ordered).size, codecs.length, 'no codec is duplicated');
}

// ---- DPR canvas sizing --------------------------------------------------
{
  const ctx = { imageSmoothingEnabled: false, imageSmoothingQuality: 'low' };
  const canvas = {
    width: 300, height: 150, style: {},
    getContext: (kind) => kind === '2d' ? ctx : null,
  };
  const f = loadFunctions(['streamCanvasElement', 'streamCanvasContext', 'resizeStreamSurface'], {
    elements: { streamCanvas: canvas },
    state: {},
    window: { innerWidth: 391, innerHeight: 845, devicePixelRatio: 3 },
  });
  f.resizeStreamSurface(391, 845);
  eq([canvas.width, canvas.height], [1173, 2535], 'canvas backing store is CSS x device DPR');
  eq([canvas.style.width, canvas.style.height], ['391px', '845px'],
    'the CSS box remains in logical pixels');
  ok(ctx.imageSmoothingEnabled && ctx.imageSmoothingQuality === 'high',
    'high-quality resampling is enabled');
}

// ---- Input coordinate mapping ------------------------------------------
{
  const canvas = {
    width: 1173, height: 2535,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 391, height: 845 }),
  };
  const f = loadFunctions(['streamCanvasElement', 'clientToStreamCss'], {
    elements: { streamCanvas: canvas },
    state: {
      streamCssWidth: 391, streamCssHeight: 845,
      streamDraw: { dx: 0, dy: 0, dw: 1173, dh: 2535 },
    },
  });
  eq(f.clientToStreamCss(0, 0), { x: 0, y: 0 }, 'top-left maps to the origin');
  eq(f.clientToStreamCss(195.5, 422.5), { x: 196, y: 423 },
    'client points use the logical CSS viewport');
  eq(f.clientToStreamCss(9999, -50), { x: 390, y: 0 },
    'input stays clamped to the streamed viewport');
}

// ---- Surface visibility and stream metadata -----------------------------
{
  const classes = new Set();
  let painted = 0;
  let resized = null;
  const sent = [];
  const f = loadFunctions(['showLiveSurface', 'updateStreamMeta'], {
    elements: { streamContainer: { classList: {
      add: (c) => classes.add(c), remove: (c) => classes.delete(c),
    } } },
    state: { streamMeta: null, ws: { readyState: 1 } },
    WebSocket: { OPEN: 1 },
    send: (m) => sent.push(m),
    lpvStreamShown: () => painted++,
    resizeStreamSurface: (w, h) => { resized = [w, h]; },
  });
  f.showLiveSurface('meta', false);
  ok(classes.has('streaming') && classes.has('visible'),
    'the stream host becomes visible even without a DOM snapshot');
  eq(painted, 0, 'the loader stays until a frame is actually painted');
  f.updateStreamMeta({ css_width: 390, css_height: 844, scale: 3,
                       frame_width: 1170, frame_height: 2532 });
  eq(resized, [390, 844], 'metadata sizes the canvas in CSS pixels');
  eq(sent[sent.length - 1], { type: 'stream_nudge' }, 'metadata requests a repaint');
  f.showLiveSurface('first frame', true);
  eq(painted, 1, 'the first painted frame retires the loading screen');
}

// ---- Keyboard-safe viewport updates ------------------------------------
{
  function runKeyboardCase(keyboardOpen) {
    const sent = [];
    let avoided = 0;
    let synced = 0;
    let resized = null;
    const f = loadFunctions(['handleLocalViewportResize'], {
      state: {
        keyboardOpen,
        mobileKeyboardActive: keyboardOpen,
        initialViewport: null,
        viewport: {},
        dpr: 1,
        ws: { readyState: 1 },
        _viewportResizeTimer: null,
      },
      window: { innerWidth: 391, innerHeight: 845, devicePixelRatio: 3 },
      WebSocket: { OPEN: 1 },
      viewportForServer: () => ({ width: 391, height: 845 }),
      send: (m) => sent.push(m),
      avoidSoftKeyboard: () => avoided++,
      resizeStreamSurface: (w, h) => { resized = [w, h]; },
      syncViewportState: () => synced++,
      setTimeout: (fn) => { fn(); return 1; },
      clearTimeout: () => {},
    });
    f.handleLocalViewportResize();
    return { sent, avoided, synced, resized, state: f.state };
  }
  const kb = runKeyboardCase(true);
  eq(kb.sent.length, 0, 'an open keyboard never sends its squashed height');
  ok(kb.avoided === 1, 'the open keyboard only adjusts the visual offset');
  const normal = runKeyboardCase(false);
  eq(normal.sent, [{ type: 'viewport', width: 391, height: 845, pixelRatio: 3 }],
    'a real resize sends logical viewport dimensions');
  eq(normal.resized, [391, 845], 'a real resize updates the DPR surface');
  ok(normal.synced === 1, 'normal resize keeps legacy viewport state in sync');
}

// ---- WebRTC SDP/ICE signaling ------------------------------------------
{
  const sent = [];
  const preferences = [];
  let remoteDescription = null;
  let remoteCandidate = null;
  const pc = {
    connectionState: 'new',
    localDescription: null,
    addTransceiver(kind, init) {
      eq(kind, 'video', 'the offer receives a video transceiver');
      eq(init, { direction: 'recvonly' }, 'the browser only receives video');
      return {
        setCodecPreferences(codecs) { preferences.push(codecs); },
      };
    },
    async createOffer() { return { type: 'offer', sdp: 'v=0 offer' }; },
    async setLocalDescription(desc) { this.localDescription = desc; },
    async setRemoteDescription(desc) { remoteDescription = desc; },
    async addIceCandidate(candidate) { remoteCandidate = candidate; },
    close() { this.connectionState = 'closed'; },
  };
  function FakePC() { return pc; }
  function FakeSessionDescription(init) { Object.assign(this, init); }
  function FakeIceCandidate(init) { Object.assign(this, init); }
  const f = loadFunctions([
    'preferVp8VideoCodecs', 'stopWebRTC', 'scheduleWebRTCRetry',
    'startVideoPresentation', 'startWebRTC', 'handleWebRTCReady',
    'handleWebRTCAnswer', 'handleWebRTCRemoteIce',
  ], {
    state: {
      ws: { readyState: 1 },
      rtc: {
        enabled: false, pc: null, connecting: false, connected: false,
        iceServers: [], videoLoopStarted: false, restartTimer: null,
      },
    },
    WebSocket: { OPEN: 1 },
    RTCPeerConnection: FakePC,
    RTCRtpReceiver: {
      getCapabilities: () => ({ codecs: [
        { mimeType: 'video/H264' },
        { mimeType: 'video/VP8' },
        { mimeType: 'video/rtx', sdpFmtpLine: 'apt=96' },
      ] }),
    },
    RTCSessionDescription: FakeSessionDescription,
    RTCIceCandidate: FakeIceCandidate,
    MediaStream: function () {},
    streamVideoElement: () => null,
    send: (m) => sent.push(m),
    warnRare: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
  });

  (async () => {
    await f.handleWebRTCReady({ ice_servers: [{ urls: 'stun:example.test' }] });
    const offer = sent.find((m) => m.type === 'webrtc_offer');
    ok(offer && offer.sdp === 'v=0 offer' && offer.sdp_type === 'offer',
      'the client sends an SDP offer over the signaling socket');
    ok(preferences.length === 1 && preferences[0][0].mimeType === 'video/VP8',
      'the receiver prefers VP8 before creating the offer');
    pc.onicecandidate({ candidate: { toJSON: () => ({ candidate: 'candidate:1 1 UDP 1 1.2.3.4 5 typ host', sdpMid: '0', sdpMLineIndex: 0 }) } });
    const ice = sent.find((m) => m.type === 'webrtc_ice_candidate');
    ok(ice && ice.candidate.sdpMid === '0', 'local candidates trickle over the socket');
    pc.onicecandidate({ candidate: null });
    ok(sent.filter((m) => m.type === 'webrtc_ice_candidate').length === 2,
      'end-of-candidates is forwarded');
    await f.handleWebRTCAnswer({ sdp: 'v=0 answer', sdp_type: 'answer' });
    ok(remoteDescription && remoteDescription.sdp === 'v=0 answer',
      'the server answer is installed on the peer connection');
    await f.handleWebRTCRemoteIce({ candidate: { candidate: 'candidate:2 1 UDP 1 5.6.7.8 9 typ host', sdpMid: '0', sdpMLineIndex: 0 } });
    ok(remoteCandidate && /candidate:2/.test(remoteCandidate.candidate),
      'remote trickle candidates are added to the peer connection');

    // The live surface also has to appear for a WebRTC-only session.
    ok(/classList\.add\('visible'\)/.test(extractFunction('showLiveSurface')),
      'the live surface helper itself shows the stream host');
    console.log(`stream transport client: ${checks} checks passed`);
  })().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
