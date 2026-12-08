// Production client.html integration for the Chrome-native capture lane.
//
// The client is a single-file app, so these checks extract the real native
// transport functions and run them with browser doubles. They verify the
// important contract: native is attempted first, server WebRTC is held ready
// while native is starting, and any native failure automatically releases the
// server WebRTC/WS fallback.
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
  assert.equal(JSON.stringify(actual), JSON.stringify(expected), label);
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

function freshNative() {
  return {
    preferred: true, decided: false, available: false, starting: false,
    active: false, connected: false, connecting: false, failed: false,
    stopping: false, pc: null, iceServers: [], capture: null,
    controllerStats: {}, peerState: 'new', pendingRemoteIce: [],
    pendingLocalIce: [], offerSent: false, hasTrack: false,
    restarting: false, deferredWebRTCReady: null,
    sawServerWebRTCReady: false,
    startTimer: null, fallbackTimer: null, firstFrameTimer: null,
    statsTimer: null, generation: 0, options: {}, status: '', lastError: '',
    everConnected: false, stats: {}, metricsStarted: false,
    presentedWindow: [], frameTimes: [], lastPresentedAt: 0,
    lastInputAt: 0, lastInputToPresentMs: 0, lastStatsLog: 0,
  };
}

function makeContext(overrides) {
  const sent = [];
  const calls = [];
  const video = {
    srcObject: null,
    paused: false,
    play() { return Promise.resolve(); },
    pause() { this.paused = true; },
    requestVideoFrameCallback() {},
    getVideoPlaybackQuality() { return {}; },
  };
  const state = {
    native: freshNative(),
    rtc: {
      enabled: false, pc: null, connecting: false, connected: false,
      iceServers: [], videoLoopStarted: false, restartTimer: null,
    },
    ws: { readyState: 1 },
    viewport: { width: 390, height: 844 },
    streamCssWidth: 390, streamCssHeight: 844, streamScale: 1,
    streamFrameWidth: 0, streamFrameHeight: 0, streamDraw: null,
    dpr: 3, sessionId: 'session-test',
  };
  const context = {
    state,
    sent,
    calls,
    video,
    WebSocket: { OPEN: 1 },
    window: {
      innerWidth: 390, innerHeight: 844, devicePixelRatio: 3,
      location: { search: '' },
      __FIXI_STREAM_LANE__: '',
    },
    URLSearchParams,
    RTCPeerConnection: FakePC,
    RTCSessionDescription: function (init) { Object.assign(this, init); },
    RTCIceCandidate: function (init) { Object.assign(this, init); },
    MediaStream: function (tracks) { this.tracks = tracks || []; },
    streamVideoElement: () => video,
    nativeCaptureRequested: () => true,
    send: (m) => sent.push(m),
    stopWebRTC: (disable) => calls.push(['stopWebRTC', disable]),
    startWebRTC: async () => calls.push(['startWebRTC']),
    scheduleWebRTCRetry: (delay) => calls.push(['scheduleWebRTCRetry', delay]),
    startVideoPresentation: () => calls.push(['startVideoPresentation']),
    resizeStreamSurface: (w, h) => calls.push(['resizeStreamSurface', w, h]),
    showLiveSurface: (reason, painted) => calls.push(['showLiveSurface', reason, painted]),
    dlog: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    console,
  };
  Object.assign(context, overrides || {});
  return context;
}

const names = [
  'clearNativeTimer', 'clearNativeTimers', 'closeNativePeer',
  'stopNativeClient', 'resetNativeTransportForConnection',
  'nativeCaptureAvailableForClient', 'nativeCaptureRequestOptions',
  'startNativeCapture', 'updateStreamGeometryFromNative',
  'nativePercentile', 'startNativeFrameMetrics',
  'updateNativeStatsSnapshot', 'startNativePeer',
  'scheduleNativeFallback', 'fallbackToServerWebRTC',
  'flushNativeRemoteIce', 'handleNativeCaptureReady',
  'handleNativeCaptureStatus', 'handleNativeCaptureError',
  'handleNativeWebRTCAnswer', 'handleNativeRemoteIce',
  'handleNativeCaptureStats', 'handleNativeCapturePeerState',
  'handleNativeAvailability', 'handleWebRTCReady',
];
const source = names.map(extractFunction).join('\n') + '\n' +
  names.map((name) => `this.${name} = ${name};`).join('\n');

function load(overrides) {
  const context = makeContext(overrides);
  vm.runInNewContext(source, context, { filename: 'client-native-functions.js' });
  return context;
}

function FakePC() {
  return {
    connectionState: 'new',
    iceConnectionState: 'new',
    localDescription: null,
    remoteDescription: null,
    transceivers: [],
    addTransceiver(kind, init) {
      this.transceivers.push({ kind, init });
      return { setCodecPreferences() {} };
    },
    async createOffer() { return { type: 'offer', sdp: 'v=0 native offer' }; },
    async setLocalDescription(desc) { this.localDescription = desc; },
    async setRemoteDescription(desc) { this.remoteDescription = desc; },
    async addIceCandidate(candidate) { this.remoteCandidate = candidate; },
    close() { this.connectionState = 'closed'; },
  };
}

(async () => {
  // 1. A server WebRTC ready is held while native is still undecided.
  {
    const f = load();
    await f.handleWebRTCReady({ ice_servers: [{ urls: 'stun:test' }] });
    ok(f.state.native.deferredWebRTCReady, 'native-first holds the early server offer');
    eq(f.sent.filter((m) => m.type === 'webrtc_offer').length, 0,
      'no server peer starts before native has had its chance');
  }

  // 2. session_info with native support starts the native lane immediately.
  {
    const f = load();
    f.handleNativeAvailability({ native_capture_available: true });
    const start = f.sent.find((m) => m.type === 'native_capture_start');
    ok(start, 'client.html requests Chrome-native capture');
    eq([start.frameRate, start.contentHint], [60, 'detail'],
      'native capture requests full-rate Chrome encoding');
    ok(f.state.native.starting, 'native start is in progress');
  }

  // 3. Native ready creates the direct peer, then answer/ICE complete it.
  {
    const f = load({ RTCPeerConnection: FakePC });
    f.state.native.decided = true;
    f.state.native.available = true;
    f.state.native.starting = true;
    await f.handleNativeCaptureReady({
      capture: { width: 1170, height: 2532, frameRate: 60 },
      ice_servers: [{ urls: 'stun:test' }],
    });
    const offer = f.sent.find((m) => m.type === 'native_webrtc_offer');
    ok(offer && offer.sdp === 'v=0 native offer', 'viewer creates the native SDP offer');
    eq(f.state.native.pc.transceivers[0], { kind: 'video', init: { direction: 'recvonly' } },
      'native peer is receive-only');
    f.state.native.pc.onicecandidate({ candidate: { toJSON: () => ({ candidate: 'candidate:1' }) } });
    ok(f.sent.some((m) => m.type === 'native_webrtc_ice_candidate'),
      'viewer ICE trickles to the controller');
    await f.handleNativeWebRTCAnswer({ sdp: 'v=0 answer', sdp_type: 'answer' });
    eq(f.state.native.pc.remoteDescription.sdp, 'v=0 answer', 'native answer is installed');
    await f.handleNativeRemoteIce({ candidate: { candidate: 'candidate:2' } });
    ok(f.state.native.pc.remoteCandidate, 'controller ICE is installed');

    f.state.native.pc.ontrack({
      streams: [{ getVideoTracks: () => [{ getSettings: () => ({ width: 1170, height: 2532, frameRate: 60 }) }] }],
      receiver: {},
      track: {},
    });
    ok(f.video.srcObject, 'Chrome MediaStreamTrack is attached to the client video');
    ok(f.calls.some((c) => c[0] === 'startVideoPresentation'),
      'the native track uses the existing canvas presentation/input path');
    f.state.native.pc.connectionState = 'connected';
    f.state.native.pc.onconnectionstatechange();
    ok(f.state.native.connected, 'native peer reaches connected state');
  }

  // 4. Any native failure stops the native lane and releases server WebRTC.
  {
    const f = load();
    f.state.native.decided = true;
    f.state.native.available = true;
    f.state.native.starting = true;
    f.state.native.deferredWebRTCReady = { ice_servers: [{ urls: 'stun:fallback' }] };
    f.handleNativeCaptureError({ message: 'getDisplayMedia failed' });
    ok(f.state.native.failed, 'native failure is terminal for this connection');
    ok(f.state.native.stopping, 'late native messages are ignored');
    ok(f.sent.some((m) => m.type === 'native_capture_stop'),
      'fallback stops server-side native capture so the encoder resumes');
    ok(f.state.rtc.enabled, 'server WebRTC is re-enabled');
    ok(f.calls.some((c) => c[0] === 'stopWebRTC' && c[1] === true),
      'the native peer/encoder path is torn down before fallback');
    ok(f.calls.some((c) => c[0] === 'startWebRTC'),
      'the held server WebRTC ready is released');
  }

  // 5. A late ready after fallback cannot leave the server encoder stopped.
  {
    const f = load();
    f.state.native.failed = true;
    f.state.native.stopping = true;
    await f.handleNativeCaptureReady({ capture: { width: 1, height: 1 } });
    ok(f.sent.some((m) => m.type === 'native_capture_stop'),
      'late native ready is rejected and stops the orphaned native lane');
  }

  // 6. Server without native support goes straight to its normal path.
  {
    const f = load();
    f.state.native.deferredWebRTCReady = { ice_servers: [] };
    f.handleNativeAvailability({ native_capture_available: false });
    ok(!f.sent.some((m) => m.type === 'native_capture_start'),
      'unsupported server never receives native capture requests');
    ok(f.calls.some((c) => c[0] === 'startWebRTC'),
      'unsupported server uses the existing server WebRTC path');
  }

  // 7. A slow offer cannot resurrect a peer after fallback.
  {
    let releaseOffer = null;
    function SlowPC() {
      return {
        connectionState: 'new', iceConnectionState: 'new',
        localDescription: null, remoteDescription: null,
        addTransceiver() { return { setCodecPreferences() {} }; },
        createOffer() {
          return new Promise((resolve) => {
            releaseOffer = () => resolve({ type: 'offer', sdp: 'v=0 stale offer' });
          });
        },
        async setLocalDescription(desc) { this.localDescription = desc; },
        async setRemoteDescription(desc) { this.remoteDescription = desc; },
        async addIceCandidate() {},
        close() { this.connectionState = 'closed'; },
      };
    }
    const f = load({ RTCPeerConnection: SlowPC });
    f.state.native.decided = true;
    f.state.native.available = true;
    f.state.native.starting = true;
    const starting = f.startNativePeer();
    ok(typeof releaseOffer === 'function', 'the offer is in flight');
    f.fallbackToServerWebRTC('test-fallback');
    releaseOffer();
    await starting;
    ok(!f.sent.some((m) => m.type === 'native_webrtc_offer'),
      'a stale offer is never sent after fallback');
  }

  // 8. A connected peer that never delivers a track must fall back.
  {
    const timers = [];
    const f = load({
      setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    });
    f.state.native.decided = true;
    f.state.native.available = true;
    f.state.native.starting = true;
    await f.startNativePeer();
    const pc = f.state.native.pc;
    pc.connectionState = 'connected';
    pc.onconnectionstatechange();
    const mediaWatchdog = timers.find((timer) => timer.ms === 8000);
    ok(mediaWatchdog, 'a connected-but-trackless native peer gets a media watchdog');
    mediaWatchdog.fn();
    ok(f.state.native.failed,
      'trackless native WebRTC falls back instead of leaving a frozen surface');
  }

  // 9. A server-side stop also restores the normal path.
  {
    const f = load();
    f.state.native.decided = true;
    f.state.native.available = true;
    f.state.native.active = true;
    f.handleNativeCaptureStatus({ stage: 'stopped' });
    ok(f.state.native.failed,
      'an externally stopped native lane releases the server fallback');
    ok(f.sent.some((m) => m.type === 'native_capture_stop'),
      'the client acknowledges/cleans an externally stopped lane');
  }

  // 10. The operator escape hatch keeps the server path.
  {
    const f = load({ nativeCaptureRequested: () => false });
    f.state.native.deferredWebRTCReady = { ice_servers: [] };
    f.handleNativeAvailability({ native_capture_available: true });
    ok(!f.sent.some((m) => m.type === 'native_capture_start'),
      '?native=0 never requests Chrome capture');
    ok(f.calls.some((c) => c[0] === 'startWebRTC'),
      '?native=0 releases the server WebRTC path');
  }

  // 11. Reconnecting with ?native=0 stops an already-active server lane.
  {
    const f = load({ nativeCaptureRequested: () => false });
    f.handleNativeAvailability({
      native_capture_available: true,
      native_capture_active: true,
    });
    ok(f.sent.some((m) => m.type === 'native_capture_stop'),
      'the operator escape hatch releases a previously active native track');
    ok(f.state.rtc.enabled, 'the normal server path is armed after the stop');
    ok(f.calls.some((c) => c[0] === 'scheduleWebRTCRetry'),
      'the server encoder gets a fresh-ready fallback watchdog');
  }

  // 12. Intentional tab/track re-acquisition holds the native lane, bounded.
  {
    const timers = [];
    const f = load({
      setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    });
    f.state.native.decided = true;
    f.state.native.available = true;
    f.state.native.active = true;
    f.state.native.connected = true;
    f.state.native.hasTrack = true;
    f.handleNativeCaptureStatus({ stage: 'restarting' });
    f.handleNativeCapturePeerState({ state: 'disconnected' });
    ok(f.state.native.restarting, 'the client knows a server re-acquire is in progress');
    ok(!f.state.native.failed,
      'the old peer closing for a tab switch does not immediately drop native');
    const watchdog = timers.find((timer) => timer.ms === 15000);
    ok(watchdog, 'a stuck re-acquire still has a bounded fallback');
    watchdog.fn();
    ok(f.state.native.failed, 'a stuck re-acquire eventually restores server video');
  }

  console.log(`native client integration: ${checks} checks passed`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
