// Operator control panel. Talks only to the REST + SSE contract in
// docs/contracts/rest-api.md.

import {
  ApiError,
  api,
  asList,
  asLog,
  asMediaGroups,
  asUploadResults,
  authHeaders,
  clearToken,
  hasToken,
  setToken,
  uploadMedia,
} from './api.js';
import { EventStream } from './events.js';
import { Preview } from './preview.js';
import {
  $,
  availableRow,
  onAirRow,
  feedRow,
  basename,
  buildCard,
  channelTone,
  clear,
  copyText,
  el,
  flatten,
  fmtBytes,
  fmtClock,
  fmtNum,
  fmtUptime,
  healthTone,
  hydrateIcons,
  iconButton,
  makeSortable,
  metricTile,
  metricTone,
  mp3Only,
  pickRow,
  renderKv,
  setIcon,
  splitPath,
  stateTone,
  toast,
  uploadRow,
} from './render.js';

const DASH = '—';
const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

// Status fields the contract defines. Events are merged through this whitelist so
// envelope keys (channel, at) never end up rendered as status.
const STATUS_KEYS = [
  'state', 'health', 'uptime_seconds', 'current_track', 'next_track', 'current_slide',
  'visualization', 'visualization_enabled', 'visualization_layer', 'encoder', 'encoder_requested', 'fps', 'speed',
  'bitrate_kbps', 'cpu_cores', 'liquidsoap_buffer', 'rtmp', 'hls', 'composer',
];

// Fields GET /api/channels/{name} adds on top of the summary. They are not merged
// from SSE, which carries the status subset only.
const DETAIL_KEYS = ['fault', 'fault_detail', 'warnings'];

// Upload: everything that differs between the two media panels. The extension
// lists are a courtesy filter for the operator, not a check — the control plane
// probes the actual contents, because a name and a Content-Type are whatever the
// uploading side says they are.
const UPLOAD = {
  audio: {
    folder: 'audio',
    noun: 'audio file',
    extensions: ['.mp3', '.flac', '.ogg', '.opus', '.m4a', '.aac', '.wav'],
    largeBytes: 250 * 1024 * 1024,
    list: () => state.playlist,
    rerender: () => renderAudioTab(),
  },
  images: {
    folder: 'images',
    noun: 'image',
    extensions: ['.jpg', '.jpeg', '.png', '.webp', '.bmp'],
    largeBytes: 40 * 1024 * 1024,
    list: () => state.slides,
    rerender: () => renderSlidesTab(),
  },
  soundboard: {
    folder: 'soundboard',
    noun: 'sound effect',
    extensions: ['.mp3', '.flac', '.ogg', '.opus', '.m4a', '.aac', '.wav'],
    largeBytes: 25 * 1024 * 1024,
    list: () => ({ saved: [], watched: [] }),
    rerender: () => renderSoundboardTab(),
  },
};

const UPLOAD_CONCURRENCY = 2;

const state = {
  channels: new Map(),
  details: new Map(),
  cards: new Map(),
  selected: null,
  plugins: [],
  presets: [],
  media: { audio: [], images: [] },
  soundboard: { clips: [], selected: null, editing: false },
  capacity: null,
  system: null,
  playlist: { saved: [], draft: [], watched: [], onair: [] },
  slides: { saved: [], draft: [], watched: [] },
  // Held apart from the config so the 1 Hz progress render cannot reset the picker.
  resolutionDraft: null,
  // Keyed by plugin name, so tuning one does not discard another's edits.
  paramDraft: {},
  // The channel the delivery form is filled in for; null until its detail lands.
  deliveryFor: null,
  // Paths the Add all buttons would append: what is visible and not yet selected.
  addable: { audio: [], images: [] },
  // Upload rows and the chosen tree live here, never re-derived from a render, so
  // a status refresh or a media reload cannot wipe a transfer in progress.
  uploads: { audio: [], images: [], soundboard: [] },
  uploadDest: { audio: 'channel', images: 'channel', soundboard: 'common' },
  scheduleRows: [],
  jobs: new Map(),
  configErrors: new Map(),
  vizActions: new Map(),
  vizGenerations: new Map(),
  vizCompletions: new Map(),
  vizPowerDesired: new Map(),
  vizPowerRequests: new Set(),
  // server: GET /api/plex, loaded once per session (and again when the create
  // dialog opens). channels: GET /api/channels/{name}/plex. jobs: the latest
  // job.progress per channel while a sync runs.
  plex: {
    server: null,
    channels: new Map(),
    jobs: new Map(),
    // Channels whose next sync result the operator asked for, so it is toasted.
    requested: new Set(),
    // Bumped by every terminal sync event; a slower HTTP answer from before it is stale.
    epoch: new Map(),
    followFor: null,
    orderBusy: false,
  },
  booted: false,
};

const preview = new Preview($('preview-video'), (text, engine) => {
  $('preview-status').textContent = text;
  $('preview-engine').textContent = engine ? `engine: ${engine}` : '';
});

// MP3-only channels have no video leg, but their Icecast mount is a plain
// stream any browser plays, so the preview listens to that instead.
const listener = { audio: null, channel: null };

function mp3FeedUrl(name) {
  const feeds = (state.details.get(name) || {}).feeds;
  const feed = Array.isArray(feeds) ? feeds.find((f) => f.rendition === 'mp3') : null;
  return feed ? feed.url : null;
}

function startListening(name) {
  stopListening();
  const url = mp3FeedUrl(name);
  if (!url) return;
  const audio = new Audio();
  const status = (text) => {
    if (listener.audio === audio) $('preview-status').textContent = text;
  };
  audio.addEventListener('playing', () => status('listening to the MP3 stream'));
  audio.addEventListener('waiting', () => status('buffering\u2026'));
  audio.addEventListener('error', () => status('the MP3 stream could not be played'));
  listener.audio = audio;
  listener.channel = name;
  audio.src = url;
  $('preview-engine').textContent = 'engine: audio';
  status('connecting\u2026');
  audio.play().catch((err) => status(`could not play: ${(err && err.message) || err}`));
}

function stopListening() {
  const audio = listener.audio;
  if (!audio) return;
  listener.audio = null;
  listener.channel = null;
  audio.pause();
  // A paused live stream keeps downloading; dropping the source closes it.
  audio.removeAttribute('src');
  audio.load();
  $('preview-status').textContent = 'preview stopped';
  $('preview-engine').textContent = '';
}

const stream = new EventStream({
  headers: (extra) => authHeaders(extra),
  onEvent: handleEvent,
  onState: setStreamState,
});

// --------------------------------------------------------------------------
// Errors
// --------------------------------------------------------------------------

function report(label, err) {
  if (err instanceof ApiError) {
    if (err.status === 401) {
      openTokenDialog('The control plane rejected that token.');
      toast('bad', label, 'unauthorized');
      return;
    }
    toast('bad', `${label} \u2014 ${err.error}`, err.detail);
    return;
  }
  toast('bad', label, err && err.message ? err.message : String(err));
}

async function guard(label, fn, okMessage) {
  try {
    const result = await fn();
    if (okMessage) toast('ok', label, okMessage);
    return result;
  } catch (err) {
    report(label, err);
    return undefined;
  }
}

// --------------------------------------------------------------------------
// Bootstrap
// --------------------------------------------------------------------------

async function main() {
  if (new URLSearchParams(location.search).has('mock')) {
    await import('./mock/mock-api.js');
    $('mock-badge').hidden = false;
  }
  wire();
  pingHealth();
  setInterval(pingHealth, 30000);

  if (!hasToken()) {
    openTokenDialog('Paste the token from the host\u2019s .env (AMBIENT_API_TOKEN).');
    return;
  }
  boot();
}

async function boot() {
  if (state.booted) return;
  state.booted = true;
  await Promise.all([loadPlugins(), loadPresets(), refreshCapacity(), loadSystem()]);
  await refreshChannels();
  stream.start();
  setInterval(() => {
    if (hasToken()) refreshCapacity();
  }, 30000);
}

async function pingHealth() {
  const dot = $('backend-dot');
  const badge = $('version-badge');
  try {
    const health = await api.health();
    dot.dataset.tone = 'ok';
    dot.title = 'control plane reachable';
    const version = String((health && health.version) || '').trim();
    badge.textContent = !version || version === 'unknown'
      ? 'version unknown'
      : version === 'mock' || version.startsWith('v') ? version : `v${version}`;
    badge.title = version && version !== 'unknown'
      ? `deployed release ${version}`
      : 'deployed release is unknown';
  } catch {
    dot.dataset.tone = 'bad';
    dot.title = 'control plane unreachable';
  }
}

// --------------------------------------------------------------------------
// Loading
// --------------------------------------------------------------------------

async function loadPlugins() {
  const data = await guard('plugins', () => api.plugins());
  if (data === undefined) return;
  state.plugins = asList(data, 'plugins', 'items').map(normalizePlugin).filter((p) => p.name);
}

function normalizePlugin(entry) {
  if (typeof entry === 'string') return { name: entry, display_name: entry };
  const manifest = entry && entry.manifest && typeof entry.manifest === 'object' ? entry.manifest : entry || {};
  return {
    name: manifest.name || entry.name || '',
    display_name: manifest.display_name || entry.display_name || manifest.name || entry.name || '',
    description: manifest.description || entry.description || '',
    cost: manifest.cost || entry.cost || null,
    available: entry.available !== false,
    preview_url: entry.preview_url || manifest.preview_url || '',
    parameters: Array.isArray(manifest.parameters) ? manifest.parameters
      : Array.isArray(entry.parameters) ? entry.parameters : [],
  };
}

async function loadPresets() {
  const data = await guard('presets', () => api.presets());
  if (data === undefined) return;
  state.presets = asList(data, 'presets', 'items').map((p) =>
    typeof p === 'string' ? { name: p, display_name: p } : { ...p, name: p.name || '' },
  ).filter((p) => p.name);
}

async function loadSystem() {
  const data = await guard('system', () => api.system());
  if (data !== undefined) state.system = data;
}

async function refreshCapacity() {
  try {
    state.capacity = await api.capacity();
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return;
    state.capacity = null;
  }
  renderTopbar();
}

/** The one place state is re-read wholesale: startup, Refresh, and every SSE (re)connect. */
async function refreshChannels() {
  const data = await guard('channels', () => api.channels());
  if (data === undefined) return;

  const list = asList(data, 'channels', 'items').map((entry) =>
    typeof entry === 'string' ? { name: entry } : entry,
  ).filter((c) => c && c.name);

  // A channel whose config will not load is absent from `channels`. Left alone it
  // would simply vanish from the panel, which is the one thing an operator must
  // not have to notice on their own.
  for (const broken of asList(data, 'errors')) {
    const name = broken && broken.channel;
    if (!name) continue;
    const detail = broken.detail || 'config failed to load';
    list.push({ name, state: 'failed', health: 'disconnected', config_error: detail });
    if (state.configErrors.get(name) !== detail) {
      state.configErrors.set(name, detail);
      logEvent({ tone: 'bad', channel: name, text: detail });
    }
  }

  const seen = new Set();
  for (const ch of list) {
    seen.add(ch.name);
    state.channels.set(ch.name, { ...(state.channels.get(ch.name) || {}), ...ch });
  }
  for (const name of [...state.channels.keys()]) {
    if (!seen.has(name)) {
      state.channels.delete(name);
      state.details.delete(name);
      const card = state.cards.get(name);
      if (card) card.root.remove();
      state.cards.delete(name);
      if (state.selected === name) selectChannel(null);
    }
  }

  renderSkipped(data);
  renderChannelList();
  renderTopbar();
  if (state.selected) loadChannelDetail(state.selected);
}

/** Directories the backend skipped — the `example` template and anything like it. */
function renderSkipped(data) {
  const note = $('channel-skipped');
  const entries = asList(data, 'ignored', 'skipped', 'hidden').map((entry) =>
    typeof entry === 'string'
      ? { name: entry, reason: '' }
      : { name: entry.name || entry.channel || entry.directory || entry.path || '', reason: entry.reason || entry.detail || '' },
  ).filter((entry) => entry.name);

  note.hidden = entries.length === 0;
  if (!entries.length) return;
  note.textContent = `${entries.length} director${entries.length === 1 ? 'y' : 'ies'} skipped: ${entries.map((e) => e.name).join(', ')}`;
  note.title = entries.map((e) => (e.reason ? `${e.name} — ${e.reason}` : e.name)).join('\n');
}

async function loadChannelDetail(name) {
  const data = await guard(`channel ${name}`, () => api.channel(name));
  if (data === undefined) return;
  state.details.set(name, data);
  const status = {};
  for (const key of [...STATUS_KEYS, ...DETAIL_KEYS]) if (key in data) status[key] = data[key];
  state.channels.set(name, { ...(state.channels.get(name) || { name }), ...status });
  if (state.selected !== name) return;

  updateCard(name);
  renderDetail();
  renderLookTab();
  renderScheduleTab();
  await Promise.all([
    loadSelection(name), loadMedia(name), loadSoundboard(name), loadChannelPlex(name),
    state.plex.server ? null : loadPlexServer(),
  ]);
  syncAudioForm();
  syncSlidesForm();
  renderPlexPanel();
  renderAudioTab();
  renderSlidesTab();
  renderSoundboardTab();
}

async function loadSelection(name) {
  const [tracks, slides] = await Promise.all([
    guard('playlist', () => api.playlist(name)),
    guard('images', () => api.images(name)),
  ]);
  if (state.selected !== name) return;
  if (tracks !== undefined) {
    state.playlist.saved = asList(tracks, 'tracks', 'playlist', 'items').map(String);
    state.playlist.draft = [...state.playlist.saved];
    state.playlist.watched = asList(tracks, 'watched').map(String);
    // `resolved` is display text, `container_paths` is what Liquidsoap answers
    // to. They are the same list, so pair them by index.
    const shown = asList(tracks, 'resolved').map(String);
    state.playlist.onair = asList(tracks, 'container_paths')
      .map((path, i) => ({ path: String(path), label: shown[i] || String(path) }));
  }
  if (slides !== undefined) {
    state.slides.saved = asList(slides, 'slides', 'images', 'items').map(String);
    state.slides.draft = [...state.slides.saved];
    state.slides.watched = asList(slides, 'watched').map(String);
  }
}

async function loadMedia(name) {
  const [audio, images] = await Promise.all([
    guard('media/audio', () => api.mediaAudio()),
    guard('media/images', () => api.mediaImages()),
  ]);
  if (audio !== undefined) state.media.audio = asMediaGroups(audio, name);
  if (images !== undefined) state.media.images = asMediaGroups(images, name);
}

async function loadSoundboard(name) {
  const data = await guard('soundboard', () => api.soundboard(name));
  if (state.selected !== name || data === undefined) return;
  state.soundboard.clips = asList(data, 'clips').filter((clip) => clip && clip.container_path);
  if (!state.soundboard.clips.some((clip) => clip.container_path === state.soundboard.selected)) {
    state.soundboard.selected = null;
    $('soundboard-arm').checked = false;
  }
}

// --------------------------------------------------------------------------
// Channel config accessors
// --------------------------------------------------------------------------

/** GET /api/channels/{name} is "full config + status" — nested or flattened. */
function config(name) {
  const detail = state.details.get(name);
  if (!detail) return {};
  return detail.config && typeof detail.config === 'object' ? detail.config : detail;
}

/**
 * Absent means on: an older config that predates the switch still draws. Read from
 * the config rather than the status field, which lags a save by one refresh and
 * would drag the toggle back under the operator.
 */
function vizEnabled(name) {
  const viz = config(name).visualization || {};
  return viz.enabled !== false;
}

function channelIsRunning(name) {
  return ['starting', 'running', 'degraded'].includes((state.channels.get(name) || {}).state);
}

/** MP3-only channels run Liquidsoap alone, so nothing visual exists to control. */
function isMp3Only(name) {
  return Boolean(name) && mp3Only({ delivery: deliveryOf(name).targets });
}

// Slides and Look drive the compositor; an MP3-only channel has none.
const COMPOSER_TABS = ['slides', 'look'];

function syncComposerTabs(audioOnly) {
  for (const tab of document.querySelectorAll('.tab')) {
    if (COMPOSER_TABS.includes(tab.dataset.tab)) tab.hidden = audioOnly;
  }
  const current = document.querySelector('.tab[aria-selected="true"]');
  if (audioOnly && current && COMPOSER_TABS.includes(current.dataset.tab)) selectTab('overview');
}

function responseGeneration(result) {
  const generation = Number(result && result.generation);
  return Number.isInteger(generation) && generation > 0 ? generation : null;
}

function queueVizCompletion(name, result, action) {
  const generation = responseGeneration(result);
  if (generation === null) return false;
  const latest = state.vizGenerations.get(name) || 0;
  if (generation < latest) return true;
  state.vizGenerations.set(name, generation);
  state.vizActions.set(name, { ...action, generation, state: 'queued' });
  const key = `${name}:${generation}`;
  const completion = state.vizCompletions.get(key);
  if (completion) {
    state.vizCompletions.delete(key);
    queueMicrotask(() => handleVisualizationEvent(name, completion));
  }
  if (state.selected === name) renderLookTab();
  return true;
}

function renderVizActionState() {
  const note = $('viz-action-state');
  if (!note) return;
  const pending = state.vizActions.get(state.selected);
  note.hidden = !pending;
  note.dataset.tone = pending && pending.state === 'failed' ? 'bad' : 'info';
  note.textContent = pending
    ? `${pending.label} · generation ${pending.generation} · ${pending.state}`
    : '';
}

// --------------------------------------------------------------------------
// Channel list
// --------------------------------------------------------------------------

function renderChannelList() {
  const host = $('channel-list');
  const names = [...state.channels.keys()].sort();

  for (const name of names) {
    if (!state.cards.has(name)) {
      state.cards.set(name, buildCard(name, {
        onSelect: (name) => { selectChannel(name); revealDetail(); },
        onStart: (n) => lifecycle(n, 'start'),
        onStop: (n) => lifecycle(n, 'stop'),
        onRestart: (n) => lifecycle(n, 'restart'),
      }));
    }
    const card = state.cards.get(name);
    if (card.root.parentNode !== host) host.append(card.root);
    card.update(state.channels.get(name), state.selected === name);
  }

  $('channel-count').textContent = names.length ? String(names.length) : '';
  $('channel-empty').hidden = names.length > 0;
}

function updateCard(name) {
  const card = state.cards.get(name);
  if (card) card.update(state.channels.get(name) || { name }, state.selected === name);
}

function selectChannel(name) {
  if (state.selected === name) return;
  if (preview.channel && preview.channel !== name) preview.stop();
  if (listener.channel && listener.channel !== name) stopListening();
  const previous = state.selected;
  state.selected = name;
  if (previous) updateCard(previous);

  $('detail-empty').hidden = Boolean(name);
  $('detail-body').hidden = !name;
  if (!name) return;

  updateCard(name);
  state.playlist = { saved: [], draft: [], watched: [], onair: [] };
  state.slides = { saved: [], draft: [], watched: [] };
  stopSoundPreview();
  state.soundboard = { clips: [], selected: null, editing: false };
  state.resolutionDraft = null;
  state.paramDraft = {};
  resetDeliveryForm();
  renderDetail();
  renderPlexPanel();
  loadChannelDetail(name);
}

async function lifecycle(name, action) {
  await guard(`${action} ${name}`, () => api[action](name), 'accepted');
  scheduleRefresh(500);
}

/** Audio only. No restart, so the refresh is just to pick up the new track. */
async function skipTrack() {
  const name = state.selected;
  if (!name) return;
  const result = await guard(`skip ${name}`, () => api.skip(name), 'accepted');
  if (result === undefined) return;
  toast('ok', 'skipped', 'the next track is on air');
  scheduleRefresh(1500);
}

/**
 * Puts one track on air through the request queue in front of the playlist.
 * `playlist` itself has no "play this one" verb, so this is the only way to
 * honour a choice. Audio only, like a skip.
 */
async function playTrack(path) {
  const name = state.selected;
  if (!name) return;
  const result = await guard(`play on ${name}`, () => api.play(name, path), 'accepted');
  if (result === undefined) return;
  toast('ok', 'now playing', basename(path));
  scheduleRefresh(1500);
}

let refreshTimer = null;

/** channel.status carries state/health/speed only, so a transition invalidates the rest. */
function scheduleRefresh(delay = 400) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => refreshChannels(), delay);
}

// --------------------------------------------------------------------------
// Detail: header + overview
// --------------------------------------------------------------------------

function renderDetail() {
  const name = state.selected;
  if (!name) return;
  const ch = state.channels.get(name) || { name };
  const cfg = config(name);
  const tone = channelTone(ch);

  $('detail-name').textContent = name;
  $('detail-stripe').dataset.tone = tone;
  $('detail-state').textContent = ch.state || 'unknown';
  $('detail-state').dataset.tone = stateTone(ch.state);
  $('detail-health').textContent = ch.health || DASH;
  $('detail-health').dataset.tone = healthTone(ch.health);
  $('detail-health').hidden = !ch.health;
  $('detail-genre').textContent = cfg.genre || '';

  const stopped = ch.state === 'stopped' || ch.state === 'failed' || !ch.state;
  $('btn-start').disabled = !stopped;
  $('btn-stop').disabled = ch.state === 'stopped';
  $('btn-restart').disabled = ch.state === 'stopped';
  $('btn-skip').disabled = ch.state === 'stopped';

  renderOverview(ch, cfg);
  renderOnAir();
  syncDeleteButton();
}

function renderOverview(ch, cfg) {
  const running = channelIsRunning(state.selected);
  const audioOnly = isMp3Only(state.selected);
  const heading = $('onair-heading');
  if (heading) heading.textContent = running ? 'Now on air' : 'Configured content';
  // No compositor means no video leg on the relay, so an MP3-only channel's
  // preview is its MP3 stream.
  const startPreview = $('btn-preview-start');
  startPreview.disabled = !running || (audioOnly && !mp3FeedUrl(state.selected));
  setIcon(startPreview, 'play', audioOnly ? 'Listen to the MP3 stream' : 'Start preview');
  $('preview-audio').disabled = audioOnly;
  $('preview-audio-only').hidden = !audioOnly;
  syncComposerTabs(audioOnly);
  // The status field reports the selected plugin whether or not it is being drawn.
  const vizOff = state.selected && !vizEnabled(state.selected);
  renderKv($('onair-kv'), [
    ['track', ch.current_track ? basename(ch.current_track) : DASH],
    ['next', ch.next_track ? basename(ch.next_track) : DASH],
    ...(audioOnly ? [] : [
      ['slide', ch.current_slide ? basename(ch.current_slide) : DASH],
      ['visualization', ch.visualization || DASH, vizOff ? '(off \u2014 selected, not rendering)' : ''],
      ['preset', cfg.preset || 'none'],
      ['color', cfg.color ? cfg.color.mode : DASH],
    ]),
  ]);

  const substituted = Boolean(ch.encoder_requested && ch.encoder && ch.encoder_requested !== ch.encoder);
  const warnings = Array.isArray(ch.warnings) ? ch.warnings : [];
  renderKv($('pipeline-kv'), [
    ...(audioOnly
      ? [['compositor', 'none', '(MP3 only \u2014 Liquidsoap alone)']]
      : [
        ['encoder', ch.encoder || DASH, substituted ? `(requested ${ch.encoder_requested} \u2014 probe failed)` : ''],
        ['resolution', resolutionOf(state.selected) || DASH],
        ['rtmp', ch.rtmp || DASH],
        ['hls', ch.hls || DASH],
      ]),
    ['liquidsoap', ch.liquidsoap_buffer || DASH],
    ['uptime', ch.state === 'running' ? fmtUptime(ch.uptime_seconds) : DASH],
    ...(ch.fault ? [['fault', ch.fault, ch.fault_detail || '']] : []),
    ...(ch.config_error ? [['config', ch.config_error]] : []),
    ...(warnings.length ? [['warnings', warnings.join(' \u00B7 ')]] : []),
  ]);

  syncResolution();
  syncDelivery();
  syncPreviewLink();


  const grid = $('metric-grid');
  clear(grid);
  if (audioOnly) {
    grid.append(metricTile('cores', fmtNum(ch.cpu_cores, 2)));
    return;
  }
  grid.append(
    metricTile('speed', fmtNum(ch.speed, 3, 'x'), metricTone('speed', ch.speed)),
    metricTile('fps', fmtNum(ch.fps, 1)),
    metricTile('bitrate', typeof ch.bitrate_kbps === 'number' ? `${Math.round(ch.bitrate_kbps)}k` : DASH),
    metricTile('cores', fmtNum(ch.cpu_cores, 2)),
  );
}

/** Resolution lives in the channel .env, so it may be reported flat or under config. */
function resolutionOf(name) {
  if (!name) return '';
  const detail = state.details.get(name) || {};
  const cfg = config(name);
  return String(cfg.resolution || detail.resolution || '');
}

function syncResolution() {
  const select = $('output-resolution');
  const current = resolutionOf(state.selected);
  select.value = state.resolutionDraft || current || '720p';
  $('btn-resolution-apply').disabled = !current || select.value === current;
}

async function applyResolution() {
  const name = state.selected;
  const target = $('output-resolution').value;
  const current = resolutionOf(name);
  if (!name || !target || target === current) return;

  // A stopped channel has no stream to interrupt: it simply starts at the new size.
  const live = (state.channels.get(name) || {}).state !== 'stopped';
  if (live) {
    const ok = await confirmRestart({
      title: `Change ${name} to ${target}?`,
      body: `The compositor is currently encoding at ${current}. Resolution is compiled into the `
        + 'filtergraph when FFmpeg launches, so it cannot be changed on a running graph the way a '
        + 'color or a visualization can.',
      cost: 'The channel restarts make-before-break: roughly a 1s gap on air, and a new YouTube ingest session.',
      note: 'Higher resolutions cost substantially more CPU per channel. Check headroom under System '
        + 'before moving up.',
      okText: `Restart ${name} at ${target}`,
    });
    if (!ok) {
      state.resolutionDraft = null;
      syncResolution();
      return;
    }
  }

  await guard(`resolution ${name}`, () => api.setResolution(name, target),
    live ? `restarting at ${target}` : `${target} \u2014 takes effect on the next start`);
  state.resolutionDraft = null;
  scheduleRefresh(800);
}

// --------------------------------------------------------------------------
// Delivery: stream key, RTMP URL, encoder, fps
//
// `.env` settings, so they only reach a new container. The control plane refuses
// them outright while the channel runs rather than moving a live broadcast, and
// the form says so instead of offering a submit that would come back 409.
// --------------------------------------------------------------------------

const ENCODERS = ['libx264', 'h264_nvenc', 'h264_qsv'];
const TARGETS = ['youtube', 'video', 'audio', 'mp3'];

const DELIVERY_INPUTS = [
  'delivery-key', 'delivery-rtmp', 'delivery-encoder', 'delivery-fps', 'delivery-fps-default',
  'target-youtube', 'target-video', 'target-audio', 'target-mp3', 'delivery-local', 'delivery-local-fps',
];

/** The targets ticked in the form, in the order the API reports them. */
function chosenTargets() {
  return TARGETS.filter((target) => $(`target-${target}`).checked);
}

/** rtmp_url, has_stream_key and fps_requested come from GET /api/channels/{name}. */
function deliveryOf(name) {
  const detail = name ? state.details.get(name) || {} : {};
  const ch = (name && state.channels.get(name)) || {};
  const reported = detail.delivery || ch.delivery;
  return {
    rtmpUrl: String(detail.rtmp_url || ''),
    encoder: String(detail.encoder_requested || ch.encoder_requested || ''),
    // Not ch.fps: that is the measured rate, and a stopped channel reports 0.
    fps: Number(detail.fps_requested) || 0,
    hasKey: Boolean(detail.has_stream_key),
    // Absent on a summary that has not loaded yet; default to the common case
    // rather than showing every channel as internal for a moment.
    targets: Array.isArray(reported) && reported.length ? reported.map(String) : ['youtube'],
    local: String(detail.local || ch.local || ''),
    localHeight: Number(detail.local_height_requested) || 0,
    localFps: Number(detail.local_fps_requested) || 0,
    editable: Boolean(name) && (ch.state === 'stopped' || ch.state === 'failed'),
  };
}

/** Only what the operator actually changed, so an untouched key is never overwritten. */
function deliveryBody() {
  const base = deliveryOf(state.selected);
  const body = {};

  const key = $('delivery-key').value.trim();
  if (key) body.stream_key = key;

  const url = $('delivery-rtmp').value.trim();
  // An empty box means "unchanged": the contract has no way to clear an RTMP URL.
  if (url && url !== base.rtmpUrl) body.rtmp_url = url;

  const encoder = $('delivery-encoder').value;
  if (!encoder) {
    if (base.encoder) body.clear_encoder = true;
  } else if (encoder !== base.encoder) {
    body.encoder = encoder;
  }

  if ($('delivery-fps-default').checked) {
    body.clear_fps = true;
  } else {
    const fps = Number($('delivery-fps').value);
    if (fps && fps !== base.fps) body.fps = fps;
  }

  const targets = chosenTargets();
  // Sent whole, and only when it actually differs: the endpoint replaces the
  // set, so an accidental submit of the same list is still a config rewrite.
  if (targets.length && targets.join(',') !== base.targets.join(',')) body.targets = targets;

  const height = Number($('delivery-local').value);
  const localFps = Number($('delivery-local-fps').value);
  if (!height && !localFps) {
    // Both boxes empty means "take whatever this delivery mode defaults to",
    // and the two defaults move together, so they are cleared together.
    if (base.localHeight || base.localFps) body.clear_local = true;
  } else {
    if (height && height !== base.localHeight) body.local_height = height;
    if (localFps && localFps !== base.localFps) body.local_fps = localFps;
  }
  return body;
}

/**
 * Every HLS feed this channel actually publishes, with its address. The in-page
 * player goes through the authenticated proxy instead; an external player
 * cannot send the bearer token, so it needs the published relay port.
 */
function syncPreviewLink() {
  const list = $('feed-list');
  const note = $('preview-link-note');
  const detail = state.details.get(state.selected) || {};
  const feeds = Array.isArray(detail.feeds) ? detail.feeds : [];
  const reachable = feeds.filter((feed) => feed.url);

  if (!reachable.length) {
    list.hidden = true;
    note.hidden = false;
    note.textContent = feeds.length
      ? 'The relay\u2019s HLS port is not published, so there is no address an external player '
        + 'could reach. Set AMBIENT_HLS_PUBLISH to expose one.'
      : '';
    return;
  }

  note.hidden = true;
  list.hidden = false;
  const rows = $('feed-rows');
  clear(rows);
  for (const feed of reachable) {
    rows.append(feedRow(feed, (url) => copyFeedUrl(url)));
  }
}

async function copyFeedUrl(url) {
  if (!url) return;
  if (await copyText(url)) {
    toast('ok', 'copied', 'paste it into VLC with Media \u203A Open Network Stream');
  } else {
    toast('warn', 'copy failed', `select and copy it by hand: ${url}`);
  }
}

function syncDelivery() {
  const name = state.selected;
  const base = deliveryOf(name);
  // An empty target set sends no `targets` key, so it would not register as a
  // change and the repopulate below would silently re-tick the boxes the
  // operator just cleared. Compare the selection itself instead.
  const retargeted = state.deliveryFor === name
    && chosenTargets().join(',') !== base.targets.join(',');
  // Before the detail load lands there is no baseline to compare against, so the
  // form is not "dirty" — it is simply not filled in yet.
  const dirty = state.deliveryFor === name
    && (retargeted || Object.keys(deliveryBody()).length > 0);

  // Repopulating a dirty form would throw away what the operator is typing, and
  // the 1 Hz progress render calls through here.
  if (!dirty) {
    setValue($('delivery-rtmp'), base.rtmpUrl);
    setValue($('delivery-encoder'), ENCODERS.includes(base.encoder) ? base.encoder : '');
    setValue($('delivery-fps'), base.fps ? String(base.fps) : '');
    for (const target of TARGETS) $(`target-${target}`).checked = base.targets.includes(target);
    setValue($('delivery-local'), base.localHeight ? String(base.localHeight) : '');
    setValue($('delivery-local-fps'), base.localFps ? String(base.localFps) : '');
    state.deliveryFor = base.encoder ? name : null;
  }

  const keyState = $('delivery-key-state');
  keyState.textContent = base.hasKey ? 'key set' : 'no key';
  keyState.dataset.tone = base.hasKey ? 'ok' : 'warn';

  const chosen = chosenTargets();
  const wantsYouTube = chosen.includes('youtube');
  // A missing key is not a warning on a channel that cannot use one.
  keyState.hidden = !wantsYouTube;

  $('delivery-local-note').textContent = chosen.includes('video')
    ? `Internal video: ${base.local}. Leave both on default and it follows the channel's own `
      + 'resolution and fps; the operator preview stays 640x360@15 either way.'
    : 'The internal video feed is off, so these only take effect if you turn it on.';

  $('delivery-reach-note').textContent = !chosen.length
    ? 'Pick at least one. A channel that delivers nowhere would render and encode into nothing.'
    : chosen.every((target) => target === 'mp3')
      ? 'MP3 only: the channel runs Liquidsoap alone \u2014 no compositor, preview, slides or '
        + 'visuals \u2014 and listeners use its MP3 stream. Add any other target to bring the compositor back.'
      : 'Pick one or more. Anything without YouTube cannot reach it even with a key stored: the '
        + 'compositor never publishes that relay path, so the publisher hook has nothing to fire on.';

  $('delivery-effective').textContent =
    `In effect: ${base.encoder || DASH} at ${base.fps || DASH} fps. "Use default" hands the setting `
    + 'back to the global one, and the answer says what that resolved to.';

  const lock = $('delivery-lock');
  lock.hidden = base.editable;
  lock.textContent = name ? `stop ${name} to change where it publishes` : '';
  for (const id of DELIVERY_INPUTS) $(id).disabled = !base.editable;
  $('delivery-fps').disabled = !base.editable || $('delivery-fps-default').checked;
  // Nothing to point a key or an ingest URL at when the YouTube leg is off.
  $('delivery-key').disabled = !base.editable || !wantsYouTube;
  $('delivery-rtmp').disabled = !base.editable || !wantsYouTube;
  // A channel that delivers nowhere cannot be applied; the API refuses it too.
  $('btn-delivery-apply').disabled = !base.editable || !dirty || chosen.length === 0;
  $('delivery-targets').dataset.empty = chosen.length === 0 ? 'true' : 'false';
}

/** Assigning an identical value can still move the caret in a focused field. */
function setValue(input, value) {
  if (input.value !== value) input.value = value;
}

function resetDeliveryForm() {
  $('delivery-key').value = '';
  $('delivery-fps-default').checked = false;
  state.deliveryFor = null;
}

async function applyDelivery() {
  const name = state.selected;
  const body = deliveryBody();
  if (!name || !Object.keys(body).length) return;

  const result = await guard(`delivery ${name}`, () => api.setDelivery(name, body));
  if (result === undefined) {
    // The typed key stays in its password field and out of every message.
    syncDelivery();
    return;
  }

  const changed = Array.isArray(result.changed) ? result.changed : [];
  if (!changed.length) {
    toast('warn', `delivery ${name}`, result.detail || 'nothing to change');
  } else {
    // Lead with where it publishes: that is the field an operator came here to
    // change, and it is the one with consequences.
    const targets = Array.isArray(result.delivery) ? result.delivery.join(' + ') : DASH;
    toast('ok', `delivery ${name} \u2014 ${changed.join(', ')}`,
      `${targets} \u00B7 ${result.encoder} at ${result.fps} fps \u00B7 ${result.detail || 'applies on the next start'}`);
  }
  // The response is the new baseline. Waiting for the refresh instead would leave
  // the form comparing against what it just replaced, i.e. dirty against itself.
  const detail = state.details.get(name);
  if (detail) {
    state.details.set(name, {
      ...detail,
      rtmp_url: result.rtmp_url,
      has_stream_key: result.has_stream_key,
      encoder_requested: result.encoder,
      fps_requested: result.fps,
      delivery: result.delivery,
      youtube: result.youtube,
      local: result.local,
      local_height_requested: result.local_height_requested,
      local_fps_requested: result.local_fps_requested,
      feeds: result.feeds,
    });
  }
  resetDeliveryForm();
  scheduleRefresh(200);
  syncDelivery();
  syncPreviewLink();
}

function syncDeleteButton() {
  const name = state.selected;
  const ch = name ? state.channels.get(name) || {} : {};
  const typed = $('delete-confirm').value.trim();
  $('btn-delete').disabled = !name || ch.state !== 'stopped' || typed !== name;
}

// --------------------------------------------------------------------------
// Detail: audio + slides
// --------------------------------------------------------------------------

function treeOf(path) {
  if (path.startsWith('common/')) return 'common';
  if (path.startsWith('channels/')) return 'channel';
  return '';
}

function renderOrderedList(listEl, items, onChange) {
  clear(listEl);
  if (!items.length) {
    listEl.append(el('li', { class: 'muted small', text: 'nothing selected' }));
    return;
  }
  items.forEach((path, index) => {
    listEl.append(pickRow(path, index, treeOf(path), {
      onMove: (from, delta) => {
        const to = from + delta;
        if (to < 0 || to >= items.length) return;
        const [moved] = items.splice(from, 1);
        items.splice(to, 0, moved);
        onChange();
      },
      onRemove: (i) => {
        items.splice(i, 1);
        onChange();
      },
    }));
  });
}

function renderReadonlyList(listEl, items) {
  clear(listEl);
  if (!items.length) {
    listEl.append(el('li', { class: 'muted small', text: 'no tracks synced yet' }));
    return;
  }
  items.forEach((path, index) => {
    const { dir, base } = splitPath(path);
    listEl.append(el('li', {}, [
      el('span', { class: 'idx', text: String(index + 1) }),
      el('span', { class: 'name', title: path }, [
        el('span', { class: 'dir', text: dir }),
        el('span', { class: 'base', text: base }),
      ]),
    ]));
  });
}

/** Renders the right-hand column and reports what an Add all would append, in list order. */
function renderAvailableList(listEl, groups, used, filterText, onAdd) {
  clear(listEl);
  const usedSet = new Set(used);
  const needle = filterText.trim().toLowerCase();
  const addable = [];
  let count = 0;
  let total = 0;
  for (const group of groups) {
    for (const item of group.items) {
      total += 1;
      if (needle && !item.path.toLowerCase().includes(needle)) continue;
      const isUsed = usedSet.has(item.path);
      listEl.append(availableRow(item.path, group.tree, isUsed, onAdd));
      if (!isUsed) addable.push(item.path);
      count += 1;
    }
  }
  if (!count) listEl.append(el('li', { class: 'muted small', text: 'no media matches' }));
  return { addable, filtered: Boolean(needle), total };
}

function syncAddAll(button, { addable, filtered, total }, noun) {
  button.disabled = addable.length === 0;
  button.textContent = addable.length ? `Add all ${addable.length}` : 'Add all';
  button.title = addable.length === 0
    ? `Every available ${noun} is already in the list.`
    : filtered
      ? `Appends the ${addable.length} unselected ${noun}s matching the filter (${total} available in total). Revert undoes it.`
      : `Appends all ${addable.length} unselected ${noun}s in the order shown. Revert undoes it.`;
}

function renderAudioTab() {
  const name = state.selected;
  if (!name) return;

  const managed = plexSource(name) !== null;
  $('audio-editor').dataset.plex = String(managed);
  $('audio-library').hidden = managed;
  $('audio-shuffle-label').hidden = managed;
  $('btn-playlist-revert').hidden = managed;
  $('btn-playlist-save').textContent = managed ? 'Save crossfade' : 'Save playlist';
  $('playlist-note').textContent = managed
    ? 'Synced from Plex, in the order Plex returned. Read-only here.'
    : 'Order is the play order. PUT replaces the whole list.';
  if (managed) {
    // A Plex sync owns the list; any local edit would be refused with 409.
    state.playlist.draft = [...state.playlist.saved];
    renderReadonlyList($('playlist-selected'), state.playlist.saved);
    $('playlist-count').textContent = String(state.playlist.saved.length);
    $('playlist-dirty').hidden = true;
    renderOnAir();
    return;
  }

  renderOrderedList($('playlist-selected'), state.playlist.draft, () => renderAudioTab());
  const available = renderAvailableList($('audio-available'), state.media.audio, state.playlist.draft, $('audio-filter').value, (path) => {
    state.playlist.draft.push(path);
    renderAudioTab();
  });
  state.addable.audio = available.addable;
  syncAddAll($('btn-playlist-add-all'), available, 'track');

  $('playlist-count').textContent = String(state.playlist.draft.length);
  $('playlist-dirty').hidden = !isDirty(state.playlist);
  renderOnAir();
  syncUpload('audio');
}

function renderSoundboardTab() {
  const name = state.selected;
  if (!name) return;
  const running = (state.channels.get(name) || {}).state === 'running';
  const needle = $('soundboard-filter').value.trim().toLowerCase();
  const clips = state.soundboard.clips.filter((clip) =>
    !needle || `${clip.name} ${clip.path}`.toLowerCase().includes(needle));
  const grid = $('soundboard-grid');
  clear(grid);
  for (const clip of clips) {
    const selected = clip.container_path === state.soundboard.selected;
    const choose = el('label', { class: 'sound-pad-select' }, [
      el('input', {
        type: 'radio',
        name: 'soundboard-clip',
        value: clip.container_path,
        checked: selected,
        onchange: () => selectSound(clip.container_path),
      }),
      el('span', { class: 'sound-pad-name', text: clip.name }),
      el('span', { class: 'sound-pad-origin', text: clip.origin }),
    ]);
    // A refresh rebuilds the grid, so the button a running preview points at
    // has to be handed over or the only way to stop it is detached.
    const playing = Boolean(soundPreviewAudio) && soundPreviewClip === clip.container_path;
    const preview = el('button', {
      class: 'tiny sound-preview',
      type: 'button',
      dataset: { name: clip.name },
      onclick: () => previewSound(clip, preview),
    });
    showPreviewState(preview, playing);
    if (playing) soundPreviewButton = preview;
    const remove = state.soundboard.editing
      ? iconButton('trash', `Delete ${clip.name}`, {
        class: 'tiny danger sound-delete',
        onclick: () => deleteSound(clip),
      })
      : null;
    grid.append(el('div', {
      class: 'sound-pad',
      dataset: { selected: String(selected) },
    }, [choose, el('div', { class: 'sound-pad-actions' }, [preview, remove])]));
  }
  syncSoundboardEdit();
  $('soundboard-empty').hidden = clips.length > 0;
  $('soundboard-empty').textContent = state.soundboard.clips.length
    ? 'no sounds match'
    : 'no sound effects uploaded';
  $('btn-soundboard-stop').disabled = !running;
  syncSoundboardSubmit(running);
  syncUpload('soundboard');
}

function selectSound(containerPath) {
  state.soundboard.selected = containerPath;
  $('soundboard-arm').checked = false;
  renderSoundboardTab();
}

function showPreviewState(button, playing) {
  const name = button.dataset.name;
  setIcon(button, playing ? 'stop' : 'play',
    playing ? `Stop preview of ${name}` : `Preview ${name} in this browser only`);
}

function syncSoundboardEdit() {
  const button = $('btn-soundboard-edit');
  const editing = state.soundboard.editing;
  button.setAttribute('aria-pressed', String(editing));
  button.title = editing ? 'Done editing: hide delete buttons' : 'Edit sounds: show delete buttons';
}

function toggleSoundboardEdit() {
  state.soundboard.editing = !state.soundboard.editing;
  renderSoundboardTab();
}

function syncSoundboardSubmit(running = (state.channels.get(state.selected) || {}).state === 'running') {
  const selected = state.soundboard.clips.find(
    (clip) => clip.container_path === state.soundboard.selected);
  const arm = $('soundboard-arm');
  arm.disabled = !running || !selected;
  if (arm.disabled) arm.checked = false;
  $('soundboard-selected').textContent = selected ? selected.name : 'No sound selected';
  $('btn-soundboard-submit').disabled = !running || !selected || !arm.checked;
}

async function submitSound() {
  const name = state.selected;
  const clip = state.soundboard.clips.find(
    (item) => item.container_path === state.soundboard.selected);
  if (!name || !clip || !$('soundboard-arm').checked) return;
  try {
    const result = await guard(
      `soundboard ${name}`,
      () => api.playSound(name, clip.container_path),
      'accepted',
    );
    if (result !== undefined) toast('ok', 'soundboard', `${clip.name} sent to stream`);
  } finally {
    $('soundboard-arm').checked = false;
    syncSoundboardSubmit();
  }
}

async function deleteSound(clip) {
  const name = state.selected;
  if (!name) return;
  const shared = clip.origin === 'common';
  const ok = await confirmRestart({
    title: `Delete ${clip.name}?`,
    chip: 'cannot be undone',
    body: shared
      ? `${clip.name} is a shared sound, so it disappears from every channel's soundboard.`
      : `${clip.name} is removed from ${name}'s soundboard.`,
    cost: 'The file is deleted. Upload it again to bring it back.',
    note: shared ? 'Built-in sounds stay deleted after an upgrade.' : '',
    okText: 'Delete sound',
  });
  if (!ok) return;
  if (soundPreviewClip === clip.container_path) stopSoundPreview();
  const result = await guard(
    `delete ${clip.name}`,
    () => api.deleteSound(name, clip.container_path),
    'deleted',
  );
  if (result === undefined) return;
  await loadSoundboard(name);
  renderSoundboardTab();
  // The pad holding the focused button is gone; keep focus inside the soundboard.
  $('soundboard-filter').focus();
}

let soundPreviewAudio = null;
let soundPreviewUrl = null;
let soundPreviewButton = null;
let soundPreviewClip = null;
// Bumped by every teardown so a blob still in flight cannot take over a newer
// preview: two overlapping clips would play at once and leak an object URL.
let soundPreviewToken = 0;

function stopSoundPreview() {
  soundPreviewToken += 1;
  if (soundPreviewAudio) soundPreviewAudio.pause();
  if (soundPreviewUrl) URL.revokeObjectURL(soundPreviewUrl);
  if (soundPreviewButton) showPreviewState(soundPreviewButton, false);
  soundPreviewAudio = null;
  soundPreviewUrl = null;
  soundPreviewButton = null;
  soundPreviewClip = null;
}

async function previewSound(clip, button) {
  if (soundPreviewClip === clip.container_path && soundPreviewAudio) {
    stopSoundPreview();
    return;
  }
  stopSoundPreview();
  const token = soundPreviewToken;
  const blob = await guard(
    `preview ${clip.name}`,
    () => api.previewSound(state.selected, clip.container_path),
  );
  if (blob === undefined || token !== soundPreviewToken) return;
  soundPreviewClip = clip.container_path;
  soundPreviewUrl = URL.createObjectURL(blob);
  soundPreviewAudio = new Audio(soundPreviewUrl);
  soundPreviewButton = button;
  showPreviewState(button, true);
  soundPreviewAudio.addEventListener('ended', stopSoundPreview, { once: true });
  try {
    await soundPreviewAudio.play();
  } catch (err) {
    stopSoundPreview();
    toast('bad', 'preview', String((err && err.message) || err));
  }
}

async function stopSoundboard() {
  const name = state.selected;
  if (!name) return;
  const result = await guard(
    `stop soundboard ${name}`,
    () => api.stopSoundboard(name),
    'accepted',
  );
  if (result !== undefined) toast('ok', 'soundboard', 'stopped');
}

/** The live playlist as Liquidsoap sees it — resolved files, not config entries. */
function renderOnAir() {
  const entries = state.playlist.onair;
  $('onair-pick').hidden = entries.length === 0;
  if (!entries.length) return;

  const ch = state.channels.get(state.selected) || {};
  const disabled = ch.state !== 'running';
  // now.json reports the repo-relative path, which is what `resolved` holds;
  // `container_paths` is the separate form Liquidsoap answers to.
  const current = ch.current_track || '';
  const list = $('onair-tracks');
  clear(list);
  entries.forEach((entry, index) => {
    list.append(onAirRow(entry, index, {
      playing: entry.label === current,
      disabled,
      onPlay: (path) => playTrack(path),
    }));
  });
  $('onair-count').textContent = String(entries.length);
  $('onair-note').textContent = disabled
    ? 'Start the channel to play a track from here.'
    : 'Every resolved track, in play order. Clicking one interrupts what is playing. '
      + 'Audio only \u2014 the video never restarts.';
}

// Form fields are seeded from config on load only. Re-deriving them on every list
// render would discard a value the operator typed before touching the list.
function syncAudioForm() {
  const audio = config(state.selected).audio || {};
  if (document.activeElement !== $('audio-shuffle')) $('audio-shuffle').checked = Boolean(audio.shuffle);
  if (document.activeElement !== $('audio-crossfade')) {
    $('audio-crossfade').value = numberOr(audio.crossfade_seconds, 5);
  }
}

function renderSlidesTab() {
  const name = state.selected;
  if (!name) return;

  renderOrderedList($('slides-selected'), state.slides.draft, () => renderSlidesTab());
  const available = renderAvailableList($('image-available'), state.media.images, state.slides.draft, $('image-filter').value, (path) => {
    state.slides.draft.push(path);
    renderSlidesTab();
  });
  state.addable.images = available.addable;
  syncAddAll($('btn-slides-add-all'), available, 'image');

  $('slides-count').textContent = String(state.slides.draft.length);
  $('slides-dirty').hidden = !isDirty(state.slides);
  syncUpload('images');
}

/** Appends rather than replaces, so the operator's existing order survives. */
function addAll(kind) {
  const pair = kind === 'audio' ? state.playlist : state.slides;
  const paths = state.addable[kind === 'audio' ? 'audio' : 'images'];
  if (!paths.length) return;
  const already = new Set(pair.draft);
  const added = paths.filter((path) => !already.has(path));
  pair.draft.push(...added);
  if (kind === 'audio') renderAudioTab();
  else renderSlidesTab();
  toast('ok', `added ${added.length} ${kind === 'audio' ? 'tracks' : 'slides'}`,
    'not saved yet — Revert undoes it, Save writes the whole ordered list');
}

function syncSlidesForm() {
  const images = config(state.selected).images || {};
  if (document.activeElement !== $('slides-order')) $('slides-order').value = images.order || 'sequential';
  if (document.activeElement !== $('slides-hold')) $('slides-hold').value = numberOr(images.hold_seconds, 20);
  if (document.activeElement !== $('slides-fade')) $('slides-fade').value = numberOr(images.fade_seconds, 2);
}

function isDirty(pair) {
  return JSON.stringify(pair.saved) !== JSON.stringify(pair.draft);
}

function numberOr(value, fallback) {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

async function savePlaylist() {
  const name = state.selected;
  if (!name) return;
  if (plexSource(name)) {
    // Plex owns tracks and the order toggle owns shuffle; only crossfade is local.
    await guard('save crossfade', () => api.patchChannel(name, {
      audio: { crossfade_seconds: Number($('audio-crossfade').value) },
    }), 'saved');
    await loadChannelDetail(name);
    return;
  }
  // PATCH first, then PUT. The list PUT is authoritative, so a server that
  // replaces the whole `audio` object on PATCH cannot drop the tracks.
  await guard('save playlist', async () => {
    await api.patchChannel(name, {
      audio: {
        shuffle: $('audio-shuffle').checked,
        crossfade_seconds: Number($('audio-crossfade').value),
      },
    });
    await api.setPlaylist(name, state.playlist.draft);
  }, `${state.playlist.draft.length} tracks`);
  await loadChannelDetail(name);
}

async function saveSlides() {
  const name = state.selected;
  if (!name) return;
  await guard('save slides', async () => {
    await api.patchChannel(name, {
      images: {
        order: $('slides-order').value,
        hold_seconds: Number($('slides-hold').value),
        fade_seconds: Number($('slides-fade').value),
      },
    });
    await api.setImages(name, state.slides.draft);
  }, `${state.slides.draft.length} slides`);
  await loadChannelDetail(name);
}

// --------------------------------------------------------------------------
// Detail: Plex playlist source
//
// Plex is the source of truth for a following channel's tracks: order, adds and
// removals. The panel shows what is followed and how the last sync went; SSE
// job.progress drives the live bar and its terminal event triggers a re-read.
// --------------------------------------------------------------------------

const PLEX_UNCONFIGURED = 'Set PLEX_URL and PLEX_TOKEN in .env';
const PLEX_TONE = { running: 'info', ok: 'ok', partial: 'warn', failed: 'bad' };
const PLEX_TERMINAL = ['ok', 'partial', 'failed'];

// `seq` discards a users/playlists answer that a newer choice has overtaken.
const PLEX_PICKERS = {
  create: { prefix: 'create-plex', seq: 0 },
  follow: { prefix: 'plex-follow', seq: 0 },
};

async function loadPlexServer() {
  try {
    state.plex.server = await api.plex();
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return;
    state.plex.server = { configured: false, detail: plexErrorText(err) };
  }
}

async function loadChannelPlex(name) {
  const epoch = state.plex.epoch.get(name) || 0;
  try {
    const data = await api.channelPlex(name);
    if ((state.plex.epoch.get(name) || 0) === epoch) state.plex.channels.set(name, data);
  } catch (err) {
    state.plex.channels.delete(name);
    if (!(err instanceof ApiError) || err.status !== 404) report(`plex ${name}`, err);
  }
}

/** The Plex source a channel follows, or null for a hand-curated channel. */
function plexSource(name) {
  const info = state.plex.channels.get(name);
  if (info && 'source' in info) return info.source || null;
  return config(name).plex || null;
}

function plexShuffle(name) {
  const info = state.plex.channels.get(name);
  if (info && typeof info.shuffle === 'boolean') return info.shuffle;
  return Boolean((config(name).audio || {}).shuffle);
}

function plexErrorText(err) {
  if (err instanceof ApiError) return err.detail || err.error;
  return String((err && err.message) || err);
}

function plexUserKey(user) {
  return user.id === null || user.id === undefined ? 'owner' : String(user.id);
}

function plexUserLabel(user) {
  if (user.owner) return `${user.name} (server owner)`;
  if (user.managed) return `${user.name} (managed profile)`;
  if (user.home) return `${user.name} (Plex Home)`;
  return `${user.name} (shared user)`;
}

function plexPlaylistLabel(playlist) {
  const n = Number(playlist.tracks) || 0;
  return `${playlist.title} \u2014 ${n} track${n === 1 ? '' : 's'}${playlist.smart ? ' \u00B7 smart' : ''}`;
}

function plexPickerNote(extra = '') {
  const server = state.plex.server || {};
  const parts = [];
  if (server.max_tracks) parts.push(`Up to ${server.max_tracks} tracks are copied to this host.`);
  if (server.sync_minutes) {
    parts.push(`Plex is re-checked every ${server.sync_minutes} min; adds, removals and order follow Plex.`);
  }
  if (extra) parts.push(extra);
  return parts.join(' ');
}

function fmtWhen(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function pickerEl(which, part) {
  return $(`${PLEX_PICKERS[which].prefix}-${part}`);
}

function plexPickerError(which, message) {
  const node = pickerEl(which, 'error');
  node.hidden = !message;
  node.textContent = message || '';
}

function placeholderOption(select, text) {
  clear(select);
  select.append(el('option', { value: '', text }));
  select.disabled = true;
}

/** { user_id, playlist, shuffle } as the API takes it, or null until a playlist is chosen. */
function plexChoice(which) {
  const user = pickerEl(which, 'user').value;
  const playlist = pickerEl(which, 'playlist').value;
  if (!user || !playlist) return null;
  const order = document.querySelector(`input[name="${PLEX_PICKERS[which].prefix}-order"]:checked`);
  return {
    user_id: user === 'owner' ? null : Number(user),
    playlist,
    shuffle: Boolean(order && order.value === 'shuffle'),
  };
}

function syncPlexPicker(which) {
  if (which === 'follow') $('btn-plex-follow-apply').disabled = plexChoice('follow') === null;
}

/** Users are fetched only here, so nothing touches Plex until a picker opens. */
async function openPlexPicker(which, current, note) {
  const picker = PLEX_PICKERS[which];
  picker.seq += 1;
  const seq = picker.seq;
  const userSelect = pickerEl(which, 'user');
  plexPickerError(which, '');
  pickerEl(which, 'note').textContent = note;
  placeholderOption(userSelect, 'loading users\u2026');
  placeholderOption(pickerEl(which, 'playlist'), DASH);
  syncPlexPicker(which);

  let users;
  try {
    users = asList(await api.plexUsers(), 'users');
  } catch (err) {
    if (seq !== picker.seq) return;
    placeholderOption(userSelect, 'unavailable');
    plexPickerError(which, `Could not load Plex users: ${plexErrorText(err)}`);
    if (err instanceof ApiError && err.status === 401) report('plex users', err);
    return;
  }
  if (seq !== picker.seq) return;
  if (!users.length) {
    placeholderOption(userSelect, 'no users');
    return;
  }
  const sorted = [...users].sort((a, b) => Number(Boolean(b.owner)) - Number(Boolean(a.owner)));
  clear(userSelect);
  for (const user of sorted) {
    userSelect.append(el('option', { value: plexUserKey(user), text: plexUserLabel(user) }));
  }
  userSelect.disabled = false;
  const wanted = current ? plexUserKey({ id: current.user_id }) : '';
  if (wanted && sorted.some((user) => plexUserKey(user) === wanted)) userSelect.value = wanted;
  await loadPlexPlaylists(which, current ? String(current.playlist) : '');
}

async function loadPlexPlaylists(which, selected = '') {
  const picker = PLEX_PICKERS[which];
  picker.seq += 1;
  const seq = picker.seq;
  const select = pickerEl(which, 'playlist');
  const user = pickerEl(which, 'user').value;
  plexPickerError(which, '');
  placeholderOption(select, 'loading playlists\u2026');
  syncPlexPicker(which);
  if (!user) return;

  let playlists;
  try {
    playlists = asList(await api.plexPlaylists(user), 'playlists');
  } catch (err) {
    if (seq !== picker.seq) return;
    placeholderOption(select, 'unavailable');
    plexPickerError(which, `Could not load playlists: ${plexErrorText(err)}`);
    return;
  }
  if (seq !== picker.seq) return;
  if (!playlists.length) {
    placeholderOption(select, 'no audio playlists');
  } else {
    clear(select);
    select.append(el('option', { value: '', text: 'choose a playlist\u2026' }));
    for (const playlist of playlists) {
      select.append(el('option', { value: String(playlist.key), text: plexPlaylistLabel(playlist) }));
    }
    select.disabled = false;
    if (selected && playlists.some((p) => String(p.key) === selected)) select.value = selected;
  }
  syncPlexPicker(which);
}

function setRadio(name, value) {
  for (const radio of document.querySelectorAll(`input[name="${name}"]`)) {
    radio.checked = radio.value === value;
  }
}

function renderPlexPanel() {
  const name = state.selected;
  if (!name) return;
  if (state.plex.followFor !== name) closePlexFollow();

  const server = state.plex.server;
  const configured = Boolean(server && server.configured);
  const source = plexSource(name);
  // Unknown server and a hand-curated channel: nothing to say yet.
  $('plex-panel').hidden = !source && !server;
  $('plex-following').hidden = !source;
  $('plex-idle').hidden = Boolean(source);

  if (!source) {
    $('plex-state').hidden = true;
    $('btn-plex-follow').hidden = !configured;
    $('plex-idle-text').textContent = !configured
      ? `${PLEX_UNCONFIGURED} to let this channel follow a Plex playlist.`
      : server.reachable === false
        ? `Plex server unreachable: ${server.detail || 'no answer'}`
        : 'This channel plays local files.';
    if (!configured) closePlexFollow();
    return;
  }

  const info = state.plex.channels.get(name) || {};
  const status = info.status || null;
  const job = state.plex.jobs.get(name) || null;
  const syncing = Boolean(job) || Boolean(info.syncing);

  $('plex-title').textContent = source.title || `playlist ${source.playlist}`;
  $('plex-user').textContent = source.user ? `(${source.user})` : '';

  const chip = $('plex-state');
  chip.hidden = false;
  chip.dataset.tone = syncing ? 'info' : status ? PLEX_TONE[status.state] || 'idle' : 'idle';
  chip.textContent = syncing ? 'syncing' : status ? status.state : 'not synced';

  const last = [];
  if (!configured) last.push(`Sync paused: ${PLEX_UNCONFIGURED}. The last synced tracks keep playing.`);
  else if (server.reachable === false) last.push(`Plex server unreachable: ${server.detail || 'no answer'}.`);
  last.push(plexLastText(status, source));
  $('plex-last').textContent = last.join(' ');

  $('plex-progress').hidden = !syncing;
  if (syncing) {
    const bar = $('plex-progress-bar');
    const done = Number(job && job.done);
    const total = Number(job && job.total);
    if (Number.isFinite(total) && total > 0) {
      bar.max = total;
      bar.value = Math.min(Number.isFinite(done) ? done : 0, total);
      $('plex-progress-text').textContent = `${Number.isFinite(done) ? done : 0} of ${total} tracks`;
    } else {
      bar.removeAttribute('value');
      $('plex-progress-text').textContent = 'contacting Plex\u2026';
    }
  }

  const warnings = (status && Array.isArray(status.warnings)) ? status.warnings : [];
  const list = $('plex-warnings');
  clear(list);
  for (const warning of warnings) list.append(el('li', { text: warning }));
  list.hidden = syncing || warnings.length === 0;

  const error = $('plex-error');
  const message = (job && job.status === 'failed' && job.detail) || (status && status.error) || '';
  error.hidden = syncing || !message;
  error.textContent = message;

  $('btn-plex-sync').disabled = syncing || !configured;
  $('btn-plex-sync').title = configured ? '' : PLEX_UNCONFIGURED;
  $('btn-plex-change').disabled = !configured;
  if (!state.plex.orderBusy) setRadio('plex-order', plexShuffle(name) ? 'shuffle' : 'ordered');
  for (const radio of document.querySelectorAll('input[name="plex-order"]')) {
    radio.disabled = state.plex.orderBusy;
  }
}

function plexLastText(status, source) {
  if (!status) return 'Not synced yet.';
  const parts = [];
  if (status.playlist && String(status.playlist) !== String(source.playlist)) {
    parts.push(`Last sync was of ${status.title || `playlist ${status.playlist}`}`);
  }
  const when = status.finished_at || status.started_at;
  if (status.state !== 'running' && when) parts.push(`Last sync ${fmtWhen(when)}`);
  if (typeof status.tracks === 'number') {
    const of = typeof status.total === 'number' && status.total !== status.tracks ? ` of ${status.total}` : '';
    parts.push(`${status.tracks}${of} tracks`);
  }
  for (const key of ['downloaded', 'removed', 'skipped']) {
    if (typeof status[key] === 'number') parts.push(`${status[key]} ${key}`);
  }
  return `${parts.join(' \u00B7 ')}.`;
}

function handlePlexJob(data) {
  const name = data.channel || String(data.job).slice('plex:'.length);
  const status = String(data.status || '');
  const terminal = PLEX_TERMINAL.includes(status);
  const total = Number(data.total);
  renderJob({
    ...data,
    channel: name,
    kind: 'Plex sync',
    progress: status === 'failed' ? undefined : terminal ? 1 : total > 0 ? Number(data.done) / total : 0,
  });

  if (!terminal) {
    state.plex.jobs.set(name, data);
    if (state.selected === name) renderPlexPanel();
    return;
  }
  state.plex.jobs.delete(name);
  state.plex.epoch.set(name, (state.plex.epoch.get(name) || 0) + 1);
  const info = state.plex.channels.get(name);
  if (info) info.syncing = false;
  // Scheduled syncs stay quiet unless something went wrong.
  if (state.plex.requested.delete(name) || status !== 'ok') {
    const counts = ['tracks', 'downloaded', 'removed', 'skipped']
      .filter((key) => typeof data[key] === 'number')
      .map((key) => `${data[key]} ${key}`)
      .join(' \u00B7 ');
    toast(PLEX_TONE[status], `Plex sync ${status} \u00B7 ${name}`, data.detail || counts);
  }
  if (state.selected === name) loadChannelDetail(name);
}

function togglePlexFollow() {
  if (!$('plex-follow').hidden) {
    closePlexFollow();
    return;
  }
  const name = state.selected;
  if (!name) return;
  const source = plexSource(name);
  state.plex.followFor = name;
  $('plex-follow').hidden = false;
  $('btn-plex-follow').setAttribute('aria-expanded', 'true');
  $('btn-plex-change').setAttribute('aria-expanded', 'true');
  $('btn-plex-follow-apply').textContent = source ? 'Switch playlist' : 'Follow playlist';
  setRadio('plex-follow-order', (source ? plexShuffle(name) : false) ? 'shuffle' : 'ordered');
  openPlexPicker('follow', source, plexPickerNote(source
    ? 'The new playlist replaces the track list on the next sync.'
    : 'The playlist replaces this channel\u2019s track list on the first sync.'));
  pickerEl('follow', 'user').focus();
}

function closePlexFollow() {
  PLEX_PICKERS.follow.seq += 1;
  state.plex.followFor = null;
  $('plex-follow').hidden = true;
  $('btn-plex-follow').setAttribute('aria-expanded', 'false');
  $('btn-plex-change').setAttribute('aria-expanded', 'false');
  plexPickerError('follow', '');
}

async function applyPlexFollow() {
  const name = state.selected;
  const choice = plexChoice('follow');
  if (!name || !choice) return;
  const apply = $('btn-plex-follow-apply');
  apply.disabled = true;
  const epoch = state.plex.epoch.get(name) || 0;
  try {
    const result = await api.followPlex(name, choice);
    if ((state.plex.epoch.get(name) || 0) === epoch) state.plex.channels.set(name, result);
    state.plex.requested.add(name);
    closePlexFollow();
    const title = (result && result.source && result.source.title) || 'playlist';
    toast('ok', `Plex \u00B7 ${name}`, `following ${title} \u2014 sync started`);
    await loadChannelDetail(name);
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) report('follow Plex playlist', err);
    plexPickerError('follow', plexErrorText(err));
    syncPlexPicker('follow');
  }
}

async function syncPlexNow() {
  const name = state.selected;
  if (!name) return;
  $('btn-plex-sync').disabled = true;
  const epoch = state.plex.epoch.get(name) || 0;
  const result = await guard(`Plex sync ${name}`, () => api.syncPlex(name));
  if (result !== undefined) {
    if ((state.plex.epoch.get(name) || 0) === epoch) state.plex.channels.set(name, result);
    state.plex.requested.add(name);
    if (result.started === false) toast('ok', `Plex sync \u00B7 ${name}`, 'already running');
  }
  if (state.selected === name) renderPlexPanel();
}

async function detachPlex() {
  const name = state.selected;
  const source = name ? plexSource(name) : null;
  if (!source) return;
  const ok = await confirmRestart({
    title: 'Detach from Plex?',
    body: `${name} stops following the Plex playlist ${source.title || source.playlist}.`,
    cost: 'Later changes in Plex no longer reach this channel.',
    note: 'The copied files and the current track list stay, and the tracks become editable here.',
    okText: 'Detach',
    chip: 'keeps files',
  });
  if (!ok) return;
  const result = await guard(`detach ${name}`, () => api.detachPlex(name), 'tracks are editable here again');
  if (result === undefined) return;
  closePlexFollow();
  await loadChannelDetail(name);
}

/** Order applies at once: the backend rewrites the playlist, and every sync reshuffles. */
async function applyPlexOrder(shuffle) {
  const name = state.selected;
  if (!name) return;
  state.plex.orderBusy = true;
  renderPlexPanel();
  await guard(`play order ${name}`, async () => {
    // Re-read the tracks so one a sync just changed is not sent back as an edit.
    const current = await api.playlist(name);
    await api.setPlaylist(name, asList(current, 'tracks', 'playlist', 'items').map(String), { shuffle });
  }, shuffle ? 'shuffle' : 'playlist order');
  state.plex.orderBusy = false;
  await loadChannelDetail(name);
  if (state.selected === name) renderPlexPanel();
}

// --------------------------------------------------------------------------
// Detail: media upload
//
// One row per file, updated in place. Rows live in state.uploads and in a list
// no render function clears, so a status refresh arriving mid-transfer cannot
// take the panel away from under the operator.
// --------------------------------------------------------------------------

let uploadSeq = 0;

function destPath(kind, destination, channel) {
  const folder = UPLOAD[kind].folder;
  return destination === 'common' ? `common/${folder}/` : `channels/${channel || '\u2026'}/${folder}/`;
}

function finished(entry) {
  return entry.status !== 'queued' && entry.status !== 'uploading';
}

function syncUpload(kind) {
  const dest = state.uploadDest[kind];
  const zone = $(`${kind}-dropzone`);
  zone.dataset.dest = dest;
  $(`${kind}-dz-tree`).textContent = dest === 'common' ? 'common' : 'channel';
  $(`${kind}-dz-path`).textContent = destPath(kind, dest, state.selected);
  $(`${kind}-dest-channel`).textContent = destPath(kind, 'channel', state.selected);
  const radio = document.querySelector(`input[name="${kind}-dest"][value="${dest}"]`);
  if (radio) radio.checked = true;
  $(`btn-${kind}-upload-clear`).hidden = !state.uploads[kind].some(finished);
}

function enqueue(kind, files) {
  const spec = UPLOAD[kind];
  const destination = state.uploadDest[kind];
  const channel = state.selected;
  const list = [...(files || [])];
  if (!list.length) return;
  if (destination === 'channel' && !channel) {
    toast('warn', 'upload', 'Select a channel first, or upload to the shared library.');
    return;
  }

  let large = 0;
  for (const file of list) {
    const known = spec.extensions.some((ext) => file.name.toLowerCase().endsWith(ext));
    const entry = {
      id: (uploadSeq += 1),
      kind,
      file,
      name: file.name,
      size: file.size,
      destination,
      channel,
      target: destPath(kind, destination, channel),
      status: known ? 'queued' : 'skipped',
      progress: 0,
      detail: known
        ? ''
        : `not one of ${spec.extensions.join(' ')} \u2014 not sent. The control plane decides what a `
          + 'file really is; this only saves you the upload.',
      abort: null,
      reported: false,
    };
    entry.path = entry.target + entry.name;
    if (known && file.size >= spec.largeBytes) {
      large += 1;
      entry.detail = `${fmtBytes(file.size)} \u2014 large; this will take a while and cannot be resumed.`;
    }
    const row = uploadRow(entry, cancelUpload);
    entry.row = row;
    state.uploads[kind].push(entry);
    $(`${kind}-upload-list`).append(row.root);
  }

  if (large) toast('warn', 'upload', `${large} file${large === 1 ? ' is' : 's are'} very large \u2014 the transfer will take a while.`);
  $(`${kind}-upload-summary`).hidden = true;
  syncUpload(kind);
  pump(kind);
}

function pump(kind) {
  const rows = state.uploads[kind];
  let running = rows.filter((entry) => entry.status === 'uploading').length;
  for (const entry of rows) {
    if (running >= UPLOAD_CONCURRENCY) break;
    if (entry.status !== 'queued') continue;
    running += 1;
    send(entry);
  }
  if (!running) finishBatch(kind);
}

async function send(entry) {
  entry.status = 'uploading';
  entry.progress = 0;
  entry.detail = '';
  entry.row.update();

  try {
    const data = await uploadMedia({
      kind: entry.kind,
      destination: entry.destination,
      channel: entry.channel,
      file: entry.file,
      onProgress: (value) => {
        entry.progress = value;
        entry.row.update();
      },
      onOpen: (abort) => {
        entry.abort = abort;
      },
    });
    const results = asUploadResults(data, entry.name);
    const result = results.find((r) => r.name === entry.name) || results[0] || { ok: true };
    if (result.ok) {
      entry.status = 'done';
      entry.progress = 1;
      entry.path = result.path || entry.path;
      entry.detail = `stored as ${entry.path}`;
    } else {
      entry.status = 'failed';
      entry.detail = [result.error, result.detail].filter(Boolean).join(' \u2014 ') || 'rejected';
    }
  } catch (err) {
    if (err instanceof ApiError && err.error === 'canceled') {
      entry.status = 'canceled';
      entry.detail = 'canceled';
    } else {
      entry.status = 'failed';
      entry.detail = err instanceof ApiError ? `${err.error} \u2014 ${err.detail}` : String((err && err.message) || err);
      if (err instanceof ApiError && err.status === 401) openTokenDialog('The control plane rejected that token.');
    }
  }

  entry.abort = null;
  entry.file = null; // the transfer is over; nothing should keep the File alive
  entry.row.update();
  pump(entry.kind);
}

function cancelUpload(entry) {
  if (entry.status === 'queued') {
    entry.status = 'canceled';
    entry.detail = 'canceled before it was sent';
    entry.file = null;
    entry.row.update();
    pump(entry.kind);
    return;
  }
  if (entry.status === 'uploading' && entry.abort) entry.abort();
}

/**
 * Directories this channel's selection is watched on. A watched folder picks a
 * new file up on its own; an explicit list never does, by design.
 */
function watchedDirs(kind) {
  const pair = UPLOAD[kind].list();
  const dirs = new Set(pair.watched.map((path) => `${String(path).replace(/\/+$/, '')}/`));
  if (dirs.size) return [...dirs];

  // The backend did not report `watched`, so read it off the selection form:
  // empty means the channel's own folder, and a glob means its parent.
  if (!pair.saved.length && state.selected) dirs.add(destPath(kind, 'channel', state.selected));
  for (const entry of pair.saved) {
    const star = entry.indexOf('*');
    if (star < 0) continue;
    const cut = entry.lastIndexOf('/', star);
    if (cut > 0) dirs.add(entry.slice(0, cut + 1));
  }
  return [...dirs];
}

function summarize(kind, stored) {
  if (kind === 'soundboard') {
    const targets = [...new Set(stored.map((entry) => entry.target))];
    return `${stored.length} sound effect${stored.length === 1 ? '' : 's'} stored in ${targets.join(', ')}.`;
  }
  const dirs = watchedDirs(kind);
  const targets = [...new Set(stored.map((entry) => entry.target))];
  const live = targets.filter((target) => dirs.some((dir) => target === dir || target.startsWith(dir)));
  const running = channelIsRunning(state.selected);
  const noun = stored.length === 1 ? UPLOAD[kind].noun : `${UPLOAD[kind].noun}s`;
  const where = `${stored.length} ${noun} stored in ${targets.join(', ')}.`;

  // The verdict below is about the channel on screen. If the operator moved on
  // while the transfer ran, say where the files went and claim nothing more.
  if (stored.some((entry) => entry.destination === 'channel' && entry.channel !== state.selected)) return where;

  if (live.length === targets.length) {
    return running
      ? `${where} That folder is directory-watched for this channel, so the upload is already `
        + 'live \u2014 the list was rewritten in place and there is nothing further to save.'
      : `${where} That folder is directory-watched, so it is ready for the next channel start `
        + 'and there is nothing further to save.';
  }
  if (!live.length) {
    return `${where} This channel selects ${kind === 'audio' ? 'tracks' : 'slides'} explicitly, so `
      + 'nothing changes on air until you add them on the left and Save.';
  }
  return running
    ? `${where} Some of it landed in a watched folder and is already live; the rest needs adding `
      + 'on the left and saving.'
    : `${where} Some of it landed in a watched folder and is ready for the next start; the rest `
      + 'needs adding on the left and saving.';
}

async function finishBatch(kind) {
  const rows = state.uploads[kind];
  if (rows.some((entry) => entry.status === 'queued' || entry.status === 'uploading')) return;
  const batch = rows.filter((entry) => !entry.reported);
  if (!batch.length) return;
  for (const entry of batch) entry.reported = true;

  const stored = batch.filter((entry) => entry.status === 'done');
  const failed = batch.filter((entry) => entry.status === 'failed');
  const skipped = batch.filter((entry) => entry.status === 'skipped');

  if (stored.length && state.selected) {
    await loadMedia(state.selected);
    await loadSoundboard(state.selected);
    renderAudioTab();
    renderSlidesTab();
    renderSoundboardTab();
  }

  const summary = $(`${kind}-upload-summary`);
  const parts = [];
  if (stored.length) parts.push(summarize(kind, stored));
  if (failed.length) parts.push(`${failed.length} rejected by the control plane \u2014 the reason is on each row.`);
  if (skipped.length) parts.push(`${skipped.length} not sent: the extension is not one this channel can play.`);
  summary.textContent = parts.join(' ');
  summary.dataset.tone = failed.length ? 'bad' : stored.length ? 'ok' : 'warn';
  summary.hidden = !parts.length;

  if (batch.length) {
    const tone = failed.length ? (stored.length ? 'warn' : 'bad') : 'ok';
    toast(tone, `upload \u00B7 ${kind}`,
      `${stored.length} stored, ${failed.length} rejected${skipped.length ? `, ${skipped.length} skipped` : ''}`);
  }
  syncUpload(kind);
}

function clearFinished(kind) {
  const keep = [];
  for (const entry of state.uploads[kind]) {
    if (finished(entry)) entry.row.root.remove();
    else keep.push(entry);
  }
  state.uploads[kind] = keep;
  $(`${kind}-upload-summary`).hidden = true;
  syncUpload(kind);
}

function wireUpload(kind) {
  const zone = $(`${kind}-dropzone`);
  const input = $(`${kind}-file-input`);

  $(`btn-${kind}-pick`).addEventListener('click', () => input.click());
  input.addEventListener('change', () => {
    enqueue(kind, input.files);
    input.value = ''; // so the same file can be chosen twice in a row
  });

  for (const radio of document.querySelectorAll(`input[name="${kind}-dest"]`)) {
    radio.addEventListener('change', () => {
      if (radio.checked) state.uploadDest[kind] = radio.value;
      syncUpload(kind);
    });
  }

  const over = (event) => {
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
    zone.dataset.over = 'true';
  };
  zone.addEventListener('dragenter', over);
  zone.addEventListener('dragover', over);
  zone.addEventListener('dragleave', (event) => {
    if (!zone.contains(event.relatedTarget)) zone.dataset.over = 'false';
  });
  zone.addEventListener('drop', (event) => {
    event.preventDefault();
    zone.dataset.over = 'false';
    enqueue(kind, event.dataTransfer && event.dataTransfer.files);
  });

  $(`btn-${kind}-upload-clear`).addEventListener('click', () => clearFinished(kind));
  syncUpload(kind);
}

// --------------------------------------------------------------------------
// Detail: look (visualization, color, preset)
// --------------------------------------------------------------------------

function renderLookTab() {
  const name = state.selected;
  if (!name) return;
  const cfg = config(name);
  const active = (state.channels.get(name) || {}).visualization || (cfg.visualization || {}).active || '';
  const enabled = vizEnabled(name);
  const running = channelIsRunning(name);
  const pending = state.vizActions.get(name);

  syncVizPower();
  renderVizActionState();

  const list = $('plugin-list');
  clear(list);
  if (!state.plugins.length) list.append(el('li', { class: 'muted small', text: 'no plugins reported' }));

  for (const plugin of state.plugins) {
    const isActive = plugin.name === active;
    const missing = plugin.available === false;
    const cost = plugin.cost && typeof plugin.cost.cores_720p30 === 'number'
      ? `${plugin.cost.cores_720p30.toFixed(2)} cores @720p30`
      : '';

    const pluginPending = pending && pending.plugin === plugin.name;
    const tag = missing
        ? { tone: 'bad', text: 'not installed' }
        : pluginPending
          ? { tone: 'info', text: pending.state }
        : isActive
          ? { tone: enabled && running ? 'ok' : 'info', text: enabled && running ? 'active' : 'selected' }
          : { tone: 'idle', text: 'installed' };

    const where = missing
      ? 'reported unavailable by the control plane'
      : `${isActive
          ? running && enabled ? 'active visualization' : 'selected for the next start'
          : running ? 'available for live switching' : 'available; switching applies on the next start'}${cost ? ` \u00B7 ${cost}` : ''}`;

    list.append(el('li', { class: 'plugin', dataset: { active: String(isActive), missing: String(missing) } }, [
      el('div', { class: 'pmeta' }, [
        el('div', { class: 'pname' }, [
          plugin.display_name || plugin.name,
          el('span', { class: 'pid', text: `  ${plugin.name}` }),
        ]),
        plugin.description ? el('div', { class: 'pdesc', text: plugin.description }) : null,
        el('div', { class: 'pcost', text: where }),
        pluginTuner(plugin),
      ]),
      el('div', { class: 'pactions' }, [
        el('span', { class: 'chip', dataset: { tone: tag.tone }, text: tag.text }),
        isActive
          ? null
          : el('button', {
              type: 'button',
              disabled: missing,
              'aria-label': `Switch visualization to ${plugin.display_name || plugin.name}`,
              title: missing
                ? 'This plugin is not available on the control plane.'
                : running ? 'Replace only the visualizer child.' : 'Save this visualization for the next start.',
              text: 'Switch',
              onclick: () => switchVisualization(plugin.name),
            }),
      ]),
    ]));
  }

  const color = cfg.color || {};
  const manual = color.manual || {};
  syncVizVisible();
  syncVizOpacity();
  for (const radio of document.querySelectorAll('input[name="color-mode"]')) {
    radio.checked = radio.value === (color.mode || 'automatic');
  }
  setColorInput('color-accent', 'color-accent-hex', manual.accent || '#4FC3F7');
  setColorInput('color-tint', 'color-tint-hex', manual.tint || '#101820');
  $('color-transition').value = numberOr(color.transition_seconds, 2);

  const select = $('preset-select');
  if (document.activeElement !== select) {
    clear(select);
    select.append(el('option', { value: '', text: '— none —' }));
    for (const preset of state.presets) {
      select.append(el('option', { value: preset.name, text: preset.display_name || preset.name }));
    }
    select.value = cfg.preset || '';
  }
  showPresetDescription();
}

function setColorInput(colorId, hexId, value) {
  const hex = /^#[0-9a-fA-F]{6}$/.test(value) ? value : '#000000';
  if (document.activeElement !== $(colorId)) $(colorId).value = hex;
  if (document.activeElement !== $(hexId)) $(hexId).value = hex.toUpperCase();
}

function showPresetDescription() {
  const preset = state.presets.find((p) => p.name === $('preset-select').value);
  $('preset-description').textContent = preset ? preset.description || '' : '';
}

function syncVizPower() {
  const name = state.selected;
  const box = $('viz-enabled');
  const note = $('viz-power-state');
  note.className = 'small vp-state';

  if (!name) {
    box.checked = true;
    box.disabled = true;
    note.textContent = '';
    return;
  }

  const saved = vizEnabled(name);
  const desired = state.vizPowerDesired.has(name) ? state.vizPowerDesired.get(name) : saved;
  const pending = state.vizActions.get(name);
  const running = channelIsRunning(name);
  if (document.activeElement !== box) box.checked = desired;
  box.disabled = false;
  $('viz-power').dataset.enabled = String(desired);

  const mode = $('viz-power-mode');
  if (mode) {
    mode.textContent = running ? 'live child control' : 'applies next start';
    mode.dataset.tone = running ? 'ok' : 'info';
  }
  const description = $('viz-power-description');
  if (description) {
    description.textContent = running
      ? (needsVizLayer(name)
        ? 'This compositor was started without a visualization layer, which saves CPU. Turning it on replaces the compositor: roughly a 1s gap and a new YouTube ingest session.'
        : 'On starts the selected visualizer child; off stops only that child, so the stream continues either way. After off, the next channel restart also drops the idle layer and frees its CPU.')
      : 'Choose whether the selected visualizer starts with the channel. This setting is saved now and applies on the next start.';
  }

  if (pending && pending.kind === 'power') {
    note.textContent = `${desired ? 'On' : 'Off'} requested. Waiting for generation ${pending.generation} to finish.`;
    return;
  }

  const active = (config(name).visualization || {}).active || '';
  if (!desired) {
    note.textContent = running
      ? `Off. ${active || 'The selected visualization'} is remembered for when it is switched back on.`
      : `Off. ${active || 'The selected visualization'} is remembered for the next start.`;
    return;
  }
  note.textContent = running
    ? 'On. The selected visualizer child is running independently of the compositor.'
    : 'On. The selected visualizer child will start with the channel.';
}

/** The running compositor has no layer to draw on, so turning it on replaces it. */
function needsVizLayer(name) {
  return channelIsRunning(name)
    && (state.channels.get(name) || {}).visualization_layer === false;
}

async function applyVizEnabled(target) {
  const name = state.selected;
  if (!name) return;
  if (target && needsVizLayer(name)) {
    const ok = await confirmRestart({
      title: `Turn the visualization on for ${name}?`,
      body: 'The compositor was started without a visualization layer to save CPU, and its '
        + 'filtergraph is fixed at launch, so it has to be replaced.',
      cost: 'The channel restarts make-before-break: roughly a 1s gap on air, and a new YouTube ingest session.',
      note: 'The visualization costs substantially more CPU while it is on. Turning it off again does not interrupt the stream.',
      okText: `Restart ${name} with the visualization`,
    });
    if (!ok) {
      $('viz-enabled').checked = vizEnabled(name);
      syncVizPower();
      return;
    }
  }
  state.vizPowerDesired.set(name, target);
  syncVizPower();
  drainVizPower(name);
}

async function drainVizPower(name) {
  if (state.vizPowerRequests.has(name)) return;
  state.vizPowerRequests.add(name);
  try {
    while (state.vizPowerDesired.has(name)) {
      const target = state.vizPowerDesired.get(name);
      if (target === vizEnabled(name)) break;

      let result;
      try {
        result = await api.setVisualizationEnabled(name, target);
      } catch (err) {
        report(`visualization ${target ? 'on' : 'off'}`, err);
        state.vizPowerDesired.set(name, vizEnabled(name));
        break;
      }

      const cfg = config(name);
      cfg.visualization = { ...(cfg.visualization || {}), enabled: target };
      state.channels.set(name, {
        ...(state.channels.get(name) || { name }),
        visualization_enabled: target,
      });

      const queued = queueVizCompletion(name, result, {
        kind: 'power',
        target,
        label: `visualization ${target ? 'on' : 'off'}`,
        success: target
          ? (result && result.composer_restarted
            ? 'compositor replaced and visualizer child started'
            : 'visualizer child started; compositor and stream unchanged')
          : 'visualizer child stopped; compositor and stream unchanged',
      });
      if (!queued) {
        toast('ok', `visualization ${target ? 'on' : 'off'}`,
          `saved \u2014 visualizer will ${target ? 'start' : 'stay off'} on the next channel start`);
      }
      if (state.selected === name) renderLookTab();
      updateCard(name);
    }
  } finally {
    state.vizPowerRequests.delete(name);
    if (state.vizPowerDesired.get(name) !== vizEnabled(name)) drainVizPower(name);
  }
}

/**
 * A plugin's own knobs. Applying settings to the active plugin replaces only
 * the isolated visualizer child, so changes remain staged behind a button.
 */
function pluginTuner(plugin) {
  const specs = Array.isArray(plugin.parameters) ? plugin.parameters : [];
  if (!specs.length) return null;

  const name = state.selected;
  const saved = ((config(name).visualization || {}).parameters || {})[plugin.name] || {};
  const draft = state.paramDraft[plugin.name] || {};
  const valueOf = (spec) => (spec.name in draft ? draft[spec.name]
    : spec.name in saved ? saved[spec.name] : spec.default);

  const dirty = specs.some((spec) => {
    const current = spec.name in saved ? saved[spec.name] : spec.default;
    return spec.name in draft && String(draft[spec.name]) !== String(current);
  });

  const rows = specs.map((spec) => {
    const value = valueOf(spec);
    const set = (raw) => {
      state.paramDraft[plugin.name] = { ...draft, [spec.name]: raw };
      renderLookTab();
    };

    let input;
    if (spec.type === 'bool') {
      input = el('input', {
        type: 'checkbox', checked: Boolean(value),
        onchange: (e) => set(e.target.checked),
      });
    } else if (spec.type === 'enum') {
      input = el('select', { onchange: (e) => set(e.target.value) },
        (spec.choices || []).map((c) => el('option', {
          value: c.value, text: c.label || c.value, selected: String(c.value) === String(value),
        })));
    } else {
      input = el('input', {
        type: 'range', min: spec.min, max: spec.max, step: spec.step, value: String(value),
        oninput: (e) => set(Number(e.target.value)),
      });
    }

    return el('label', { class: 'ptune-row', title: spec.description || '' }, [
      el('span', { class: 'ptune-label', text: spec.label || spec.name }),
      input,
      spec.type === 'bool' || spec.type === 'enum'
        ? null
        : el('span', { class: 'ptune-value num', text: String(value) }),
    ]);
  });

  return el('details', { class: 'ptune', open: dirty }, [
    el('summary', { class: 'small', text: `Tune \u00B7 ${specs.length} settings` }),
    ...rows,
    el('div', { class: 'row' }, [
      el('span', {
        class: 'small muted',
        text: dirty
          ? channelIsRunning(name) && (config(name).visualization || {}).active === plugin.name
            ? 'Apply restarts only the active visualizer child; the compositor and stream continue.'
            : 'Apply saves these settings for the next time this visualization starts.'
          : '',
      }),
      el('span', { class: 'spacer' }),
      el('button', {
        type: 'button', disabled: !dirty, text: 'Reset',
        onclick: () => { delete state.paramDraft[plugin.name]; renderLookTab(); },
      }),
      el('button', {
        type: 'button', disabled: !dirty, text: 'Apply',
        onclick: () => applyParameters(plugin, specs),
      }),
    ]),
  ]);
}

async function applyParameters(plugin, specs) {
  const name = state.selected;
  const saved = ((config(name).visualization || {}).parameters || {})[plugin.name] || {};
  const draft = state.paramDraft[plugin.name] || {};
  const values = {};
  for (const spec of specs) {
    values[spec.name] = spec.name in draft ? draft[spec.name]
      : spec.name in saved ? saved[spec.name] : spec.default;
  }

  const result = await guard(`tune ${plugin.name}`,
    () => api.setPluginParameters(name, plugin.name, values));
  if (result === undefined) return;

  delete state.paramDraft[plugin.name];
  const active = (config(name).visualization || {}).active === plugin.name;
  const running = channelIsRunning(name);
  const queued = queueVizCompletion(name, result, {
    kind: 'parameters',
    plugin: plugin.name,
    label: `${plugin.display_name || plugin.name} settings`,
    success: 'settings applied; visualizer child restarted, compositor and stream unchanged',
  });
  if (!queued) {
    toast('ok', plugin.display_name || plugin.name,
      active && running && vizEnabled(name)
        ? 'settings applied'
        : 'settings saved for the next time this visualization starts');
  }
  await loadChannelDetail(name);
  scheduleRefresh();
}

/**
 * Standby rides the compositor overlay's timeline `enable`, so it lands in one
 * frame. The visualizer child keeps rendering; `enabled` is what stops it.
 */
function syncVizVisible() {
  const name = state.selected;
  const box = $('viz-visible');
  const note = $('viz-visible-note');
  const built = vizEnabled(name);
  const visible = (config(name).visualization || {}).visible !== false;
  const running = channelIsRunning(name);

  $('viz-standby').hidden = !built;
  if (document.activeElement !== box) box.checked = visible;
  box.disabled = !built;
  const label = $('viz-visible-label');
  if (label) label.textContent = running ? 'showing on air' : 'show on next start';
  const mode = $('viz-visible-mode');
  if (mode) {
    mode.textContent = running ? 'live · one frame' : 'applies next start';
    mode.dataset.tone = running ? 'ok' : 'info';
  }
  note.textContent = visible
    ? ''
    : running
      ? 'On standby: the visualizer child is still rendering and using CPU.'
      : 'Hidden when the channel next starts.';
}

async function applyVizVisible(visible) {
  const name = state.selected;
  if (!name) return;
  const result = await guard('visualization', () => api.setVisible(name, visible), 'accepted');
  if (result === undefined) {
    await loadChannelDetail(name);
    return;
  }
  toast('ok', visible ? 'visualization showing' : 'visualization hidden', result.detail || '');
  await loadChannelDetail(name);
}


function syncVizOpacity() {
  const name = state.selected;
  const slider = $('viz-opacity');
  const value = $('viz-opacity-value');
  const opacity = Number((config(name).visualization || {}).opacity ?? 0.65);
  const percent = Math.round(Math.max(0, Math.min(1, opacity)) * 100);
  if (document.activeElement !== slider) slider.value = String(percent);
  value.textContent = `${slider.value}%`;
  const mode = $('viz-opacity-mode');
  if (mode) {
    const running = channelIsRunning(name);
    mode.textContent = running ? 'live · one frame' : 'applies next start';
  }
  const description = $('viz-switch-description');
  if (description) {
    description.textContent = channelIsRunning(name)
      ? 'Every installed plugin can switch while the channel runs. Switching replaces only the visualizer child; the compositor PID and YouTube ingest session stay unchanged while the framekeeper supplies transparent fallback during the handoff.'
      : 'Choose any installed plugin for the next start. The saved selection does not start a stopped channel.';
  }
}


async function applyVizOpacity() {
  const name = state.selected;
  if (!name) return;
  const opacity = Number($('viz-opacity').value) / 100;
  const result = await guard(
    'visualization opacity', () => api.setVisualizationOpacity(name, opacity), 'accepted');
  if (result === undefined) {
    await loadChannelDetail(name);
    return;
  }
  const cfg = config(name);
  cfg.visualization = { ...(cfg.visualization || {}), opacity };
  $('viz-opacity-value').textContent = `${Math.round(opacity * 100)}%`;
  toast('ok', 'visualization opacity', result.detail || 'saved');
}


async function switchVisualization(plugin) {
  const name = state.selected;
  if (!name) return;
  const live = channelIsRunning(name);
  const enabled = vizEnabled(name);
  const error = $('viz-error');
  error.hidden = true;

  try {
    const result = await api.setVisualization(name, plugin);
    const cfg = config(name);
    cfg.visualization = { ...(cfg.visualization || {}), active: plugin };
    state.channels.set(name, { ...(state.channels.get(name) || { name }), visualization: plugin });
    updateCard(name);
    const display = (state.plugins.find((entry) => entry.name === plugin) || {}).display_name || plugin;
    const queued = queueVizCompletion(name, result, {
      kind: 'switch',
      plugin,
      label: `switch to ${display}`,
      success: `${display} applied; visualizer replaced live; compositor and stream unchanged`,
    });
    if (!queued && live && !enabled) {
      toast('ok', 'visualization', `${plugin} selected; visualizer remains off`);
    } else if (!queued) {
      toast('ok', 'visualization', `${plugin} \u2014 will be on air at the next start`);
    }
    renderLookTab();
    scheduleRefresh(400);
  } catch (err) {
    report('visualization', err);
  }
}

async function saveColor() {
  const name = state.selected;
  if (!name) return;
  const mode = document.querySelector('input[name="color-mode"]:checked');
  await guard('color', () => api.setColor(name, {
    mode: mode ? mode.value : 'automatic',
    manual: { accent: $('color-accent').value, tint: $('color-tint').value },
    transition_seconds: Number($('color-transition').value),
  }), 'applied');
  loadChannelDetail(name);
}

async function applyPreset() {
  const name = state.selected;
  const preset = $('preset-select').value;
  if (!name || !preset) return;
  const error = $('viz-error');
  error.hidden = true;
  try {
    await api.applyPreset(name, preset);
    toast('ok', 'preset', preset);
    loadChannelDetail(name);
  } catch (err) {
    report('preset', err);
  }
}

// --------------------------------------------------------------------------
// Detail: schedule
// --------------------------------------------------------------------------

function renderScheduleTab() {
  const name = state.selected;
  if (!name) return;
  const schedule = config(name).schedule || {};
  if (document.activeElement !== $('schedule-tz')) {
    $('schedule-tz').value = schedule.timezone || 'UTC';
  }
  const rules = Array.isArray(schedule.rules) ? schedule.rules : [];
  const host = $('schedule-rules');
  clear(host);
  state.scheduleRows = [];
  if (!rules.length) host.append(el('p', { class: 'muted small', text: 'No rules. The channel keeps its own settings all day.' }));
  for (const rule of rules) addScheduleRow(rule);
}

function addScheduleRow(rule = {}) {
  const host = $('schedule-rules');
  const placeholder = host.querySelector('p');
  if (placeholder) placeholder.remove();

  const nameInput = el('input', { type: 'text', value: rule.name || '', placeholder: 'morning' });
  const whenInput = el('input', { type: 'text', value: rule.when || '', placeholder: '06:00-11:00', pattern: '([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]' });
  const dateInput = el('input', { type: 'date', value: rule.date || '' });

  const presetSelect = el('select');
  presetSelect.append(el('option', { value: '', text: '— preset —' }));
  for (const preset of state.presets) {
    presetSelect.append(el('option', { value: preset.name, text: preset.display_name || preset.name }));
  }
  if (rule.preset && !state.presets.some((p) => p.name === rule.preset)) {
    presetSelect.append(el('option', { value: rule.preset, text: `${rule.preset} (unknown)` }));
  }
  presetSelect.value = rule.preset || '';

  const dayBoxes = new Map();
  const days = el('div', { class: 'days' });
  for (const day of WEEKDAYS) {
    const box = el('input', { type: 'checkbox' });
    box.checked = Array.isArray(rule.days) && rule.days.includes(day);
    dayBoxes.set(day, box);
    days.append(el('label', {}, [box, day]));
  }

  const row = el('div', { class: 'rule' }, [
    el('label', {}, ['name', nameInput]),
    el('label', {}, ['window', whenInput]),
    // not a <label>: wrapping seven checkboxes in one label makes the first of
    // them inherit the whole group's text as its accessible name.
    el('div', { class: 'rule-field' }, [el('span', { class: 'rule-label', text: 'days' }), days]),
    el('label', {}, ['date', dateInput]),
    el('label', {}, ['preset', presetSelect]),
    iconButton('trash', 'Remove rule', { class: 'danger', onclick: () => {
      row.remove();
      state.scheduleRows = state.scheduleRows.filter((r) => r.root !== row);
    } }),
  ]);

  host.append(row);
  state.scheduleRows.push({
    root: row,
    read() {
      const picked = WEEKDAYS.filter((day) => dayBoxes.get(day).checked);
      return {
        name: nameInput.value.trim(),
        preset: presetSelect.value,
        when: whenInput.value.trim() || null,
        days: picked.length ? picked : null,
        date: dateInput.value || null,
      };
    },
  });
}

async function saveSchedule() {
  const name = state.selected;
  if (!name) return;
  const rules = state.scheduleRows.map((row) => row.read());
  for (const rule of rules) {
    if (!rule.name || !rule.preset) {
      toast('warn', 'schedule', 'every rule needs a name and a preset');
      return;
    }
    if (!rule.when && !rule.date) {
      toast('warn', 'schedule', `rule “${rule.name}” needs a window or a date`);
      return;
    }
  }
  await guard('save schedule', () => api.patchChannel(name, {
    schedule: { timezone: $('schedule-tz').value.trim() || 'UTC', rules },
  }), `${rules.length} rules`);
  loadChannelDetail(name);
}

// --------------------------------------------------------------------------
// Detail: logs
// --------------------------------------------------------------------------

let logTimer = null;

async function refreshLogs() {
  const name = state.selected;
  if (!name) return;
  const body = await guard('logs', () => api.logs({
    channel: name,
    service: $('log-service').value,
    lines: $('log-lines').value,
  }));
  if (body === undefined) return;

  const { text, path } = asLog(body);
  const pathEl = $('log-path');
  pathEl.textContent = path;
  pathEl.title = path;

  const out = $('log-output');
  const pinned = out.scrollTop + out.clientHeight >= out.scrollHeight - 24;
  out.textContent = text || '(empty)';
  if (pinned) out.scrollTop = out.scrollHeight;
}

function syncLogFollow() {
  clearInterval(logTimer);
  logTimer = null;
  if ($('log-follow').checked) logTimer = setInterval(refreshLogs, 5000);
}

// --------------------------------------------------------------------------
// Topbar, system dialog
// --------------------------------------------------------------------------

function pickNumber(obj, keys) {
  for (const key of keys) {
    let node = obj;
    for (const part of key.split('.')) {
      node = node && typeof node === 'object' ? node[part] : undefined;
    }
    if (typeof node === 'number' && Number.isFinite(node)) return node;
  }
  return null;
}

function renderTopbar() {
  const channels = [...state.channels.values()];
  const running = channels.filter((c) => c.state === 'running').length;
  const cap = state.capacity || {};
  const max = pickNumber(cap, ['max_channels', 'limits.max_channels', 'channels_max'])
    ?? pickNumber(state.system || {}, ['max_channels', 'limits.max_channels']);

  $('stat-channels').textContent = max ? `${channels.length}/${max}` : String(channels.length);
  $('stat-running').textContent = String(running);

  const used = pickNumber(cap, ['cores_used', 'used_cores', 'projected_cores', 'projected', 'cores.used'])
    ?? channels.reduce((sum, c) => sum + (typeof c.cpu_cores === 'number' ? c.cpu_cores : 0), 0);
  const total = pickNumber(cap, ['cores_total', 'total_cores', 'cores_available_total', 'cores', 'host_cores', 'cores.total'])
    ?? pickNumber(state.system || {}, ['cores', 'cpu_cores', 'host.cores']);
  const headroom = pickNumber(cap, ['headroom_cores', 'cores_available', 'available_cores', 'headroom', 'available', 'cores.available'])
    ?? (total === null ? null : total - used);

  $('stat-cores').textContent = total === null ? fmtNum(used, 2) : `${used.toFixed(2)}/${total.toFixed(1)}`;
  const headroomEl = $('stat-headroom');
  headroomEl.textContent = headroom === null ? DASH : headroom.toFixed(2);
  headroomEl.style.color = headroom !== null && headroom < 0.5 ? 'var(--bad)' : '';
}

function renderSystemDialog() {
  renderKv($('system-kv'), flatten(omit(state.system || {}, ['encoders'])));

  const list = $('encoder-list');
  clear(list);
  const encoders = state.system && state.system.encoders;
  const entries = Array.isArray(encoders)
    ? encoders.map((e) => (typeof e === 'string' ? { name: e, available: true } : { ...e, name: e.encoder || e.name }))
    : Object.entries(encoders || {}).map(([name, value]) => ({
        name,
        available: value === true || (value && value.available === true),
        detail: value && typeof value === 'object' ? value.detail || value.reason || '' : '',
      }));
  if (!entries.length) list.append(el('li', { class: 'muted small', text: 'no probe results reported' }));
  for (const entry of entries) {
    list.append(el('li', {}, [
      el('span', { class: 'dot', dataset: { tone: entry.available ? 'ok' : 'bad' } }),
      entry.name || '?',
      el('span', { class: 'muted small', text: entry.detail || entry.reason || (entry.available ? 'probe ok' : 'unavailable') }),
    ]));
  }

  const cap = state.capacity || {};
  renderKv($('capacity-kv'), flatten(cap));
  const used = pickNumber(cap, ['cores_used', 'used_cores', 'projected_cores', 'projected'])
    ?? [...state.channels.values()].reduce((s, c) => s + (typeof c.cpu_cores === 'number' ? c.cpu_cores : 0), 0);
  const total = pickNumber(cap, ['cores_total', 'total_cores', 'cores', 'host_cores']);
  const fill = $('capacity-fill');
  const ratio = total ? Math.max(0, Math.min(1, used / total)) : 0;
  fill.style.width = `${(ratio * 100).toFixed(1)}%`;
  fill.dataset.tone = ratio > 0.9 ? 'bad' : ratio > 0.75 ? 'warn' : 'ok';
}

function omit(obj, keys) {
  const copy = { ...obj };
  for (const key of keys) delete copy[key];
  return copy;
}

// --------------------------------------------------------------------------
// SSE
// --------------------------------------------------------------------------

const STREAM_TONE = {
  connected: 'ok',
  connecting: 'info',
  reconnecting: 'warn',
  dropped: 'warn',
  unauthorized: 'bad',
  idle: 'idle',
};

function setStreamState(status) {
  const pill = $('sse-pill');
  pill.textContent = `events: ${status}`;
  pill.dataset.tone = STREAM_TONE[status] || 'idle';
  if (status === 'connected') {
    // No event log exists upstream, so a reconnect re-reads rather than replays.
    state.vizActions.clear();
    state.vizGenerations.clear();
    state.vizCompletions.clear();
    state.vizPowerRequests.clear();
    state.vizPowerDesired.clear();
    refreshChannels();
    if (state.selected) loadChannelDetail(state.selected);
  }
  if (status === 'unauthorized') openTokenDialog('The event stream rejected that token.');
}

function mergeStatus(name, payload) {
  if (!name) return;
  if (!state.channels.has(name)) {
    scheduleRefresh(0);
    return;
  }
  const previous = state.channels.get(name);
  const next = { ...previous };
  for (const key of STATUS_KEYS) {
    if (payload[key] !== undefined) next[key] = payload[key];
  }
  state.channels.set(name, next);
  if (previous.state !== next.state) scheduleRefresh();
  updateCard(name);
  if (state.selected === name) renderDetail();
}

function handleEvent(name, payload) {
  const data = payload && typeof payload === 'object' ? payload : {};
  const channel = data.channel || null;

  switch (name) {
    case 'channel.status':
      mergeStatus(channel, data);
      logEvent({
        // The merged record, so the tone knows an MP3-only channel has no speed.
        tone: channelTone({ ...state.channels.get(channel), state: data.state, health: data.health, speed: data.speed }),
        channel,
        at: data.at,
        text: `${data.state || '?'}${data.health ? ` / ${data.health}` : ''}`,
      });
      break;
    case 'channel.progress':
      mergeStatus(channel, data);
      break;
    case 'channel.track':
      mergeStatus(channel, {
        current_track: data.current_track || data.track,
        next_track: data.next_track || data.next,
      });
      logEvent({ tone: 'idle', channel, at: data.at, text: `track ${basename(data.current_track || data.track || '')}` });
      break;
    case 'channel.slide':
      mergeStatus(channel, { current_slide: data.current_slide || data.slide });
      break;
    case 'channel.visualization':
      handleVisualizationEvent(channel, data);
      break;
    case 'watchdog.event':
      logEvent({
        tone: data.recovered || data.action === 'recovered' ? 'warn' : 'bad',
        channel,
        at: data.at,
        text: describe(data, ['fault', 'action', 'reason', 'detail', 'message']),
      });
      toast(data.recovered ? 'warn' : 'bad', `watchdog${channel ? ` \u00B7 ${channel}` : ''}`,
        describe(data, ['fault', 'action', 'reason', 'detail', 'message']));
      break;
    case 'capacity.warning':
      logEvent({ tone: 'warn', channel, at: data.at, text: describe(data, ['detail', 'message', 'reason']) });
      toast('warn', 'capacity', describe(data, ['detail', 'message', 'reason']));
      refreshCapacity();
      break;
    case 'job.progress':
      if (String(data.job || '').startsWith('plex:')) handlePlexJob(data);
      else renderJob(data);
      break;
    default:
      logEvent({ tone: 'idle', channel, at: data.at, text: `${name} ${describe(data, [])}` });
  }
}

function handleVisualizationEvent(channel, data) {
  const generation = Number(data.generation);
  const hasGeneration = Number.isInteger(generation) && generation > 0;
  const latest = state.vizGenerations.get(channel) || 0;
  if (hasGeneration && generation < latest) return;
  if (hasGeneration && generation > latest) state.vizGenerations.set(channel, generation);

  const active = data.visualization || data.active;
  if (active) mergeStatus(channel, { visualization: active });
  const enabled = data.visualization_enabled !== undefined
    ? data.visualization_enabled
    : data.enabled;
  if (enabled !== undefined) mergeStatus(channel, { visualization_enabled: enabled });
  const cfg = config(channel);
  if (cfg.visualization) {
    if (active) cfg.visualization.active = active;
    if (enabled !== undefined) cfg.visualization.enabled = enabled;
    if (data.visible !== undefined) cfg.visualization.visible = data.visible;
    if (data.opacity !== undefined) cfg.visualization.opacity = data.opacity;
  }

  const pending = state.vizActions.get(channel);
  const matches = pending && hasGeneration && generation === pending.generation;
  const eventState = String(data.state || '').toLowerCase();
  const failed = Boolean(data.error) || ['error', 'failed', 'failure'].includes(eventState);
  const succeeded = data.applied === true
    || ['applied', 'complete', 'completed', 'succeeded', 'success'].includes(eventState);
  const terminal = failed || succeeded
    || ['superseded', 'canceled', 'cancelled'].includes(eventState);
  if (matches) {
    if (terminal) {
      state.vizActions.delete(channel);
      if (failed) {
        toast('bad', pending.label, data.detail || data.error || 'visualizer action failed');
      } else if (succeeded) {
        toast('ok', pending.label, data.detail || pending.success);
      }
      scheduleRefresh();
    } else {
      pending.state = eventState || 'pending';
    }
  } else if (hasGeneration && terminal) {
    state.vizCompletions.set(`${channel}:${generation}`, data);
    for (const key of state.vizCompletions.keys()) {
      const [savedChannel, savedGeneration] = key.split(':');
      if (savedChannel === channel && Number(savedGeneration) < generation) {
        state.vizCompletions.delete(key);
      }
    }
  }

  if (state.selected === channel) renderLookTab();
  logEvent({
    tone: data.error ? 'bad' : data.applied === true ? 'ok' : 'info',
    channel,
    at: data.at,
    text: data.detail || `visualization ${active || data.action || data.state || ''}`,
  });
}

function describe(data, keys) {
  for (const key of keys) {
    if (typeof data[key] === 'string' && data[key]) return data[key];
  }
  const rest = omit(data, ['channel', 'at']);
  const parts = Object.entries(rest).map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`);
  return parts.join(' ') || '(no detail)';
}

function logEvent({ tone = 'idle', channel, at, text, id, progress }) {
  const host = $('event-log');
  let row = id ? state.jobs.get(id) : null;

  if (!row) {
    row = el('li', { dataset: { tone } }, [
      el('span', { class: 'ev-time', text: fmtClock(at) }),
      el('span', { class: 'ev-chan', text: channel || 'system' }),
      el('span', { class: 'ev-text', text }),
    ]);
    if (typeof progress === 'number') {
      const bar = el('div', { class: 'ev-bar' }, [el('span')]);
      row.append(bar);
    }
    host.prepend(row);
    if (id) state.jobs.set(id, row);
    while (host.children.length > 80) {
      const last = host.lastElementChild;
      for (const [key, node] of state.jobs) if (node === last) state.jobs.delete(key);
      last.remove();
    }
  } else {
    row.dataset.tone = tone;
    row.children[0].textContent = fmtClock(at);
    row.children[2].textContent = text;
  }

  const bar = row.querySelector('.ev-bar > span');
  if (bar && typeof progress === 'number') {
    bar.style.width = `${Math.max(0, Math.min(100, progress * (progress <= 1 ? 100 : 1))).toFixed(0)}%`;
  }
  return row;
}

function renderJob(data) {
  const id = data.id || data.job_id || data.job || 'job';
  const progress = typeof data.progress === 'number' ? data.progress : undefined;
  const status = data.status || data.state || '';
  const pct = progress === undefined ? '' : ` ${(progress * (progress <= 1 ? 100 : 1)).toFixed(0)}%`;
  logEvent({
    tone: status === 'failed' ? 'bad'
      : status === 'partial' ? 'warn'
        : ['done', 'complete', 'ok'].includes(status) ? 'ok' : 'info',
    channel: data.channel,
    at: data.at,
    id,
    progress,
    text: `${data.kind || data.name || id}${status ? ` ${status}` : ''}${pct}`,
  });
}

// --------------------------------------------------------------------------
// Dialogs
// --------------------------------------------------------------------------

function openTokenDialog(message) {
  const dialog = $('token-dialog');
  const error = $('token-error');
  error.hidden = !message;
  error.textContent = message || '';
  $('token-input').value = '';
  if (!dialog.open) dialog.showModal();
}

/**
 * Gate for anything that is not a live change. The stream stops for about a second,
 * so the cost is stated before the operator commits, never after.
 */
function confirmRestart({ title, body, cost, note, okText, chip = 'not a live change' }) {
  const dialog = $('confirm-dialog');
  $('confirm-title').textContent = title;
  $('confirm-chip').textContent = chip;
  $('confirm-body').textContent = body;
  $('confirm-cost').textContent = cost;
  $('confirm-note').textContent = note || '';
  $('confirm-note').hidden = !note;
  $('btn-confirm-ok').textContent = okText;

  return new Promise((resolve) => {
    const finish = (value) => {
      dialog.removeEventListener('close', onClose);
      $('btn-confirm-ok').removeEventListener('click', onOk);
      $('btn-confirm-cancel').removeEventListener('click', onCancel);
      resolve(value);
    };
    const onOk = () => {
      dialog.removeEventListener('close', onClose);
      dialog.close();
      finish(true);
    };
    const onCancel = () => dialog.close();
    const onClose = () => finish(false);

    $('btn-confirm-ok').addEventListener('click', onOk);
    $('btn-confirm-cancel').addEventListener('click', onCancel);
    dialog.addEventListener('close', onClose);
    dialog.showModal();
  });
}

function openCreateDialog() {
  $('create-error').hidden = true;
  setRadio('create-source', 'local');
  syncCreateSource();
  $('create-dialog').showModal();
  // Re-checked on every open: .env may have changed since the page loaded.
  loadPlexServer().then(() => syncCreateSource());
}

function createSource() {
  const radio = document.querySelector('input[name="create-source"]:checked');
  return radio ? radio.value : 'local';
}

function syncCreateSource() {
  const server = state.plex.server;
  const configured = Boolean(server && server.configured);
  const plexRadio = $('create-source-plex');
  plexRadio.disabled = !configured;
  if (!configured && plexRadio.checked) setRadio('create-source', 'local');

  const note = $('create-plex-unavailable');
  note.hidden = configured && server.reachable !== false;
  note.textContent = !server ? 'Checking Plex\u2026'
    : !configured ? `${PLEX_UNCONFIGURED} to use a Plex playlist.`
      : `Plex server unreachable: ${server.detail || 'no answer'}`;

  const usePlex = createSource() === 'plex';
  const opening = usePlex && $('create-plex').hidden;
  $('create-plex').hidden = !usePlex;
  if (opening) {
    openPlexPicker('create', null, plexPickerNote('The channel can start once the first sync finishes.'));
  } else if (!usePlex) {
    PLEX_PICKERS.create.seq += 1;
  }
}

async function submitCreate() {
  const name = $('create-name').value.trim();
  const error = $('create-error');

  // Only identity and audio source; the rest is set on the channel afterwards.
  const body = {
    name,
    genre: $('create-genre').value.trim(),
  };
  if (createSource() === 'plex') {
    const choice = plexChoice('create');
    if (!choice) {
      error.hidden = false;
      error.textContent = 'Choose a Plex playlist, or switch the audio source to Local files.';
      return;
    }
    body.plex = choice;
  }

  try {
    const result = await api.createChannel(body);
    $('create-dialog').close();
    const plex = result && result.plex;
    if (plex) state.plex.requested.add(name);
    toast('ok', 'channel created', plex
      ? `${name} \u2014 following ${plex.title}. Set its delivery and output, then start it once the Plex sync finishes.`
      : `${name} \u2014 set its delivery, output and audio, then start it.`);
    await refreshChannels();
    selectChannel(name);
  } catch (err) {
    error.hidden = false;
    error.textContent = err instanceof ApiError ? `${err.error}: ${err.detail}` : String(err);
  }
}

async function deleteChannel() {
  const name = state.selected;
  if (!name) return;
  await guard(`delete ${name}`, () => api.deleteChannel(name), 'deleted');
  $('delete-confirm').value = '';
  selectChannel(null);
  await refreshChannels();
}

// --------------------------------------------------------------------------
// Wiring
// --------------------------------------------------------------------------

// On a phone the channel list and the detail pane are stacked, so selecting a card has to
// bring the detail into view; wide layouts show both at once and never scroll.
const compactLayout = window.matchMedia('(max-width: 1100px)');

function scrollToPane(selector) {
  const target = document.querySelector(selector);
  if (target && compactLayout.matches) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function revealDetail() {
  scrollToPane('#detail-body');
}

function wire() {
  hydrateIcons();
  $('btn-back').addEventListener('click', () => scrollToPane('.pane-side'));
  $('btn-refresh').addEventListener('click', () => {
    refreshChannels();
    refreshCapacity();
    pingHealth();
  });
  $('btn-token').addEventListener('click', () => openTokenDialog(''));
  $('btn-new-channel').addEventListener('click', () => openCreateDialog());
  $('btn-system').addEventListener('click', async () => {
    await Promise.all([loadSystem(), refreshCapacity()]);
    renderSystemDialog();
    $('system-dialog').showModal();
  });
  $('btn-system-close').addEventListener('click', () => $('system-dialog').close());
  $('btn-clear-events').addEventListener('click', () => {
    clear($('event-log'));
    state.jobs.clear();
  });

  $('token-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const value = $('token-input').value.trim();
    if (!value) return;
    setToken(value);
    $('token-input').value = '';
    $('token-dialog').close();
    state.booted = false;
    stream.stop();
    boot(); // boot() starts the event stream itself
  });
  $('btn-token-cancel').addEventListener('click', () => $('token-dialog').close());
  $('btn-token-forget').addEventListener('click', () => {
    clearToken();
    stream.stop();
    state.booted = false;
    toast('warn', 'token', 'forgotten on this browser');
  });

  $('create-form').addEventListener('submit', (event) => {
    event.preventDefault();
    submitCreate();
  });
  $('btn-create-cancel').addEventListener('click', () => $('create-dialog').close());
  for (const radio of document.querySelectorAll('input[name="create-source"]')) {
    radio.addEventListener('change', () => syncCreateSource());
  }
  $('create-plex-user').addEventListener('change', () => loadPlexPlaylists('create'));
  $('plex-follow-user').addEventListener('change', () => loadPlexPlaylists('follow'));
  $('plex-follow-playlist').addEventListener('change', () => syncPlexPicker('follow'));
  $('btn-plex-follow').addEventListener('click', () => togglePlexFollow());
  $('btn-plex-change').addEventListener('click', () => togglePlexFollow());
  $('btn-plex-follow-cancel').addEventListener('click', () => closePlexFollow());
  $('btn-plex-follow-apply').addEventListener('click', () => applyPlexFollow());
  $('btn-plex-sync').addEventListener('click', () => syncPlexNow());
  $('btn-plex-detach').addEventListener('click', () => detachPlex());
  for (const radio of document.querySelectorAll('input[name="plex-order"]')) {
    radio.addEventListener('change', (event) => applyPlexOrder(event.target.value === 'shuffle'));
  }

  $('btn-start').addEventListener('click', () => lifecycle(state.selected, 'start'));
  $('btn-stop').addEventListener('click', () => lifecycle(state.selected, 'stop'));
  $('btn-restart').addEventListener('click', () => lifecycle(state.selected, 'restart'));
  $('btn-skip').addEventListener('click', () => skipTrack());
  $('delete-confirm').addEventListener('input', syncDeleteButton);
  $('btn-delete').addEventListener('click', () => deleteChannel());
  $('output-resolution').addEventListener('change', (event) => {
    state.resolutionDraft = event.target.value;
    syncResolution();
  });
  $('btn-resolution-apply').addEventListener('click', () => applyResolution());
  $('viz-enabled').addEventListener('change', (event) => applyVizEnabled(event.target.checked));

  for (const id of DELIVERY_INPUTS) {
    $(id).addEventListener('input', () => syncDelivery());
    $(id).addEventListener('change', () => syncDelivery());
  }
  $('btn-delivery-apply').addEventListener('click', () => applyDelivery());

  $('tabs').addEventListener('click', (event) => {
    const tab = event.target.closest('.tab');
    if (tab) selectTab(tab.dataset.tab);
  });

  $('btn-preview-start').addEventListener('click', () => {
    if (!state.selected) return;
    if (isMp3Only(state.selected)) {
      startListening(state.selected);
    } else {
      stopListening();
      preview.start(state.selected);
    }
  });
  $('btn-preview-stop').addEventListener('click', () => {
    preview.stop();
    stopListening();
  });
  $('viz-visible').addEventListener('change', (event) => applyVizVisible(event.target.checked));
  $('viz-opacity').addEventListener('input', (event) => {
    $('viz-opacity-value').textContent = `${event.target.value}%`;
  });
  $('viz-opacity').addEventListener('change', () => applyVizOpacity());
  $('preview-audio').addEventListener('change', (event) => preview.setAudio(event.target.checked));
  $('preview-video').addEventListener('click', () => $('preview-video').play().catch(() => {}));

  $('audio-filter').addEventListener('input', () => renderAudioTab());
  $('soundboard-filter').addEventListener('input', () => renderSoundboardTab());
  $('soundboard-arm').addEventListener('change', () => syncSoundboardSubmit());
  $('btn-soundboard-submit').addEventListener('click', () => submitSound());
  $('btn-soundboard-stop').addEventListener('click', () => stopSoundboard());
  $('btn-soundboard-edit').addEventListener('click', () => toggleSoundboardEdit());
  $('image-filter').addEventListener('input', () => renderSlidesTab());
  $('btn-playlist-add-all').addEventListener('click', () => addAll('audio'));
  $('btn-slides-add-all').addEventListener('click', () => addAll('images'));
  $('btn-playlist-save').addEventListener('click', () => savePlaylist());
  $('btn-playlist-revert').addEventListener('click', () => {
    state.playlist.draft = [...state.playlist.saved];
    renderAudioTab();
  });
  $('btn-slides-save').addEventListener('click', () => saveSlides());
  $('btn-slides-revert').addEventListener('click', () => {
    state.slides.draft = [...state.slides.saved];
    renderSlidesTab();
  });

  makeSortable($('playlist-selected'), (from, to) => {
    const [moved] = state.playlist.draft.splice(from, 1);
    state.playlist.draft.splice(to, 0, moved);
    renderAudioTab();
  });
  makeSortable($('slides-selected'), (from, to) => {
    const [moved] = state.slides.draft.splice(from, 1);
    state.slides.draft.splice(to, 0, moved);
    renderSlidesTab();
  });

  wireUpload('audio');
  wireUpload('images');
  wireUpload('soundboard');
  // A file dropped anywhere else would otherwise navigate away from the panel,
  // taking any unsaved list edit with it.
  for (const type of ['dragover', 'drop']) {
    document.addEventListener(type, (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target || !target.closest('.dropzone')) event.preventDefault();
    });
  }

  bindColor('color-accent', 'color-accent-hex');
  bindColor('color-tint', 'color-tint-hex');
  $('btn-color-save').addEventListener('click', () => saveColor());
  $('preset-select').addEventListener('change', showPresetDescription);
  $('btn-preset-apply').addEventListener('click', () => applyPreset());

  $('btn-rule-add').addEventListener('click', () => addScheduleRow());
  $('btn-schedule-save').addEventListener('click', () => saveSchedule());

  $('btn-log-refresh').addEventListener('click', () => refreshLogs());
  $('log-service').addEventListener('change', () => refreshLogs());
  $('log-lines').addEventListener('change', () => refreshLogs());
  $('log-follow').addEventListener('change', syncLogFollow);
}

function bindColor(colorId, hexId) {
  $(colorId).addEventListener('input', () => {
    $(hexId).value = $(colorId).value.toUpperCase();
  });
  $(hexId).addEventListener('change', () => {
    const value = $(hexId).value.trim();
    if (/^#[0-9a-fA-F]{6}$/.test(value)) $(colorId).value = value;
    else $(hexId).value = $(colorId).value.toUpperCase();
  });
}

function selectTab(name) {
  for (const tab of document.querySelectorAll('.tab')) {
    tab.setAttribute('aria-selected', String(tab.dataset.tab === name));
  }
  for (const panel of document.querySelectorAll('.tabpanel')) {
    panel.hidden = panel.dataset.panel !== name;
  }
  if (name === 'logs') refreshLogs();
}

main();
