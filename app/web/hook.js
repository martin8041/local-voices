// Local Voices hook: runs inside TTS.Monster's own overlay page (served from 127.0.0.1:7861).
//
// TTS.Monster's overlay keeps its own Streamlabs connection, queue (one at a time), thresholds,
// skip/pause and banned words. This hook:
//   1. watches generateTTS (called when a donation reaches the front of the queue). If the message
//      has a local voice tag ("gassy: hi"), TTS.Monster parts still go to TTS.Monster with the same
//      request, local parts are made on this PC, and the overlay gets one stitched clip to play.
//      Anything else passes through untouched; any error falls back to the original request.
//   2. reports incoming Streamlabs events (queue page + early generation of local parts),
//   3. reports when each TTS actually starts/stops playing (queue page + timed auto-clips).
(() => {
  'use strict';
  if (window.__localVoicesHook) return;
  window.__localVoicesHook = true;

  const GENERATE = 'https://us-central1-tts-monster.cloudfunctions.net/generateTTS';
  const METADATA = 'https://wutface.tts.monster';
  const originalFetch = window.fetch.bind(window);
  const client = crypto.randomUUID();
  const stats = { mixed: 0, passed: 0, fallbacks: 0, lastError: '' };
  let ttsmVoices = [];
  let ttsmInfo = null;
  // TTS.Monster caches its public sound effect list in localStorage (name/id only is read).
  function soundNames() {
    try {
      const raw = JSON.parse(localStorage.getItem('soundBites') || 'null');
      const list = Array.isArray(raw) ? raw : raw && raw.soundBites;
      return (list || []).map(b => String(b.name || b.id || '')).filter(Boolean).slice(0, 300);
    } catch { return []; }
  }

  const post = (path, body, ms = 8000) => originalFetch('/__local/hook/' + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    signal: AbortSignal.timeout(ms),  // a stuck Local Voices never holds up the TTS.Monster queue
  });
  const quiet = (path, body) => post(path, body).catch(() => {});

  function target(input) {
    try {
      const raw = typeof input === 'string' || input instanceof URL ? String(input) : input && input.url;
      return new URL(raw, location.href).href.replace(/\/+$/, '');
    } catch { return ''; }
  }

  function linkOf(j) {
    const r = j && (j.result || j.data) || {};
    return r.link || (r.data && r.data.link) || null;
  }

  // ---------- 1. generateTTS ----------
  async function handleGenerate(input, options, body) {
    const data = body.data;
    let plan;
    try {
      const r = await post('request', {
        message: data.message, ai: data.ai === true, event: data.details && data.details.event,
        provider: data.details && data.details.provider,
        raw: data.details && data.details.raw, test: !!(data.details && data.details.test),
      });
      plan = await r.json();
    } catch (err) {
      stats.lastError = 'server unreachable';
      return originalFetch(input, options); // Local Voices not running: behave exactly like stock
    }

    if (plan.blocked) {
      // Same outcome as a TTS.Monster banned word: the overlay logs it and moves to the next donation.
      console.warn('[LOCAL VOICES] TTS blocked:', plan.blocked);
      return new Response(JSON.stringify({ result: { blocked: true } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (!plan.mix) {
      stats.passed++;
      // fallback: the local voice can't run right now, so TTS.Monster reads the text (local tags removed)
      const opts = plan.fallback ? { ...options, body: JSON.stringify({ ...body, data: { ...data, message: plan.fallback } }) } : options;
      const pending = originalFetch(input, opts);
      pending.then(r => r.clone().json()).then(j => {
        const link = linkOf(j);
        quiet(link ? 'link' : 'failed', { item: plan.item, link, why: link ? '' : 'no link from TTS.Monster' });
      }).catch(err => quiet('failed', { item: plan.item, why: String(err && err.message || err) }));
      return pending;
    }

    // Mixed message: TTS.Monster parts with the same request, only the message narrowed.
    for (const part of plan.mix.ttsm) {
      const narrowed = JSON.stringify({ ...body, data: { ...data, message: part.message } });
      originalFetch(input, { ...options, body: narrowed })
        .then(r => r.json())
        .then(j => {
          const link = linkOf(j);
          return post('part', link ? { mix: plan.mix.id, index: part.index, link }
                                   : { mix: plan.mix.id, index: part.index, error: 'no link: ' + JSON.stringify(j).slice(0, 200) });
        })
        .catch(err => quiet('part', { mix: plan.mix.id, index: part.index, error: String(err && err.message || err) }));
    }
    stats.mixed++;
    // Firebase callable response shape: {"result": {...}}; the overlay reads .link and plays it.
    return new Response(JSON.stringify({ result: { link: location.origin + plan.mix.link } }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    });
  }

  window.fetch = function (input, options) {
    const url = target(input);
    if (url === METADATA) {
      const pending = originalFetch(input, options);
      pending.then(r => r.clone().json()).then(j => {
        if (j && j.status === 200 && j.message && Array.isArray(j.message.voices)) {
          // stock voices + the account's custom voices (strings or {name})
          ttsmVoices = [...j.message.voices, ...(Array.isArray(j.message.customVoices) ? j.message.customVoices : [])]
            .map(v => String(typeof v === 'string' ? v : (v && v.name) || '').trim().toLowerCase()).filter(Boolean);
          // Only the minimums (numbers/flags) leave this page; the config also holds tokens, which are never sent.
          const th = j.message.thresholds || {}, safe = {};
          for (const k of ['bits', 'tips', 'resub', 'extension', 'channelPoints']) {
            const t = th[k];
            if (t && typeof t === 'object') safe[k] = { enabled: !!t.enabled, minAi: +t.minAi, minDefault: +t.minDefault };
          }
          ttsmInfo = { thresholds: safe, sounds: soundNames() };
          heartbeat();
        }
      }).catch(() => {});
      return pending;
    }
    if (url !== GENERATE || !options || typeof options.body !== 'string') return originalFetch(input, options);
    let body;
    try { body = JSON.parse(options.body); } catch { return originalFetch(input, options); }
    if (!body || !body.data || typeof body.data.message !== 'string') return originalFetch(input, options);
    return handleGenerate(input, options, body).catch(err => {
      stats.fallbacks++;
      stats.lastError = String(err && err.message || err);
      console.warn('[LOCAL VOICES] failed, using TTS.Monster as normal:', stats.lastError);
      return originalFetch(input, options);
    });
  };

  // ---------- 2. incoming Streamlabs events (socket.io frames) ----------
  function onSocketFrame(text) {
    if (typeof text !== 'string' || !text.startsWith('42')) return;
    let arr;
    try { arr = JSON.parse(text.replace(/^42(\/[^,]*,)?\d*/, '')); } catch { return; }
    if (!Array.isArray(arr) || arr[0] !== 'event' || !arr[1]) return;
    const ev = arr[1];
    const list = Array.isArray(ev.message) ? ev.message : [ev.message];
    for (const m of list) {
      if (!m || typeof m.message !== 'string' || !m.message.trim()) continue;
      quiet('arrived', { type: ev.type, name: m.name || m.display_name || m.from || '',
        amount: m.formatted_amount || m.formattedAmount || m.amount || m.months || '', message: m.message });
    }
  }
  const NativeWS = window.WebSocket;
  window.WebSocket = new Proxy(NativeWS, {
    construct(T, args) {
      const ws = new T(...args);
      try {
        if (/streamlabs/i.test(String(args[0]))) ws.addEventListener('message', e => onSocketFrame(e.data));
      } catch {}
      return ws;
    },
  });

  // ---------- 3. actual playback (Howler html5 audio elements) ----------
  const tracked = new WeakMap();
  const realSrc = el => { const s = el.currentSrc || el.src || ''; return s.startsWith('data:') ? '' : s; };
  function finish(el, reason) {
    const t = tracked.get(el);
    if (!t || t.done || !t.started) return;
    t.done = true;
    quiet('play', { link: t.src, phase: 'end', at: Date.now(), reason, played: el.currentTime || null });
  }
  function track(el) {
    const src = realSrc(el);
    if (!src) return;
    const prev = tracked.get(el);
    if (prev && prev.src === src && !prev.done) return;
    if (prev && !prev.done) finish(el, 'replaced');
    const t = { src, started: false, done: false };
    tracked.set(el, t);
    if (el.__lvListening) return;
    el.__lvListening = true;
    el.addEventListener('playing', () => {
      const cur = tracked.get(el);
      if (!cur || cur.started || cur.done || cur.src !== realSrc(el)) return;
      cur.started = true;
      // currentTime is how far in it already is (normally ~0); back-date the start by that much.
      quiet('play', { link: cur.src, phase: 'start', at: Date.now() - 1000 * (el.currentTime || 0),
        duration: Number.isFinite(el.duration) ? el.duration : null });
    });
    el.addEventListener('ended', () => finish(el, 'ended'));
    el.addEventListener('pause', () => { if (!el.ended) finish(el, 'stopped'); });
    el.addEventListener('emptied', () => finish(el, 'stopped'));
  }
  const nativePlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    try { track(this); } catch {}
    return nativePlay.apply(this, args);
  };

  // ---------- queue size from the overlay's own log lines ----------
  const nativeInfo = console.info.bind(console);
  console.info = function (...args) {
    try {
      const m = /^\[QUEUE\].*\(Size: (\d+), Active: (\d+)\)/.exec(String(args[0]));
      if (m) quiet('queue', { size: +m[1], active: +m[2] });
    } catch {}
    return nativeInfo(...args);
  };

  function heartbeat() {
    if (ttsmInfo && !ttsmInfo.sounds.length) ttsmInfo.sounds = soundNames();
    quiet('status', { client, ttsmVoices, ttsmInfo, ...stats });
  }
  setInterval(heartbeat, 15000);
  setTimeout(heartbeat, 3000);
  nativeInfo('[LOCAL VOICES] hook installed');
})();
