'use strict';

const $ = (id) => document.getElementById(id);
const state = { events: [], recordings: [], selected: null, status: null, detailGeneration: 0, eventVersion: '', recordingLimit: 24, preview: [{}, {}] };
const zone = 'America/Los_Angeles';
const dateTime = new Intl.DateTimeFormat('en-US', { timeZone: zone, month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short' });
const shortTime = new Intl.DateTimeFormat('en-US', { timeZone: zone, month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const clockTime = new Intl.DateTimeFormat('en-US', { timeZone: zone, hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short' });
const environmentNames = { hardware: 'Physical robot', simulation: 'Simulation', analysis: 'Analysis', planned: 'Planned' };
const statusNames = { completed: 'Completed', incomplete: 'Incomplete', planned: 'Planned', failed: 'Failed' };

function node(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}
function scalar(value) { return value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value); }
function timestamp(value) {
  if (value == null || value === '') return NaN;
  if (typeof value === 'number') return value < 1e12 ? value * 1000 : value;
  return Date.parse(value);
}
function formatTime(value, formatter = dateTime) { const t = timestamp(value); return Number.isFinite(t) ? formatter.format(t) : 'Source time unavailable'; }
function bytes(value) {
  if (!Number.isFinite(Number(value))) return '—';
  const n = Number(value);
  return n >= 1024 ** 3 ? `${(n / 1024 ** 3).toFixed(1)} GiB` : n >= 1024 ** 2 ? `${(n / 1024 ** 2).toFixed(0)} MiB` : `${(n / 1024).toFixed(0)} KiB`;
}
function duration(value) { const seconds = Number(value); return Number.isFinite(seconds) && value != null ? seconds >= 60 ? `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s` : `${seconds.toFixed(seconds < 10 ? 1 : 0)}s` : 'Duration unavailable'; }
function safeURL(value) {
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) return null;
  const url = new URL(value, location.origin);
  return url.origin === location.origin ? url.href : null;
}
async function api(path) {
  const response = await fetch(path, { cache: 'no-store', credentials: 'same-origin' });
  if (!response.ok) throw new Error(response.status === 401 || response.status === 403 ? 'Access is restricted. Sign in to this journal.' : `Journal request failed (${response.status}).`);
  return response.json();
}
function showConnection(message) { $('connection-warning').hidden = !message; $('connection-warning').textContent = message || ''; }
function badge(environment) { return node('span', `badge ${environment}`, environmentNames[environment] || environment || 'Unclassified'); }
function outcome(status) { return node('span', `outcome ${status}`, statusNames[status] || status || 'Outcome not recorded'); }

function renderStatus(data) {
  state.status = data;
  const recording = data.recording || {};
  const cameras = data.cameras || [];
  const cloud = data.mode === 'cloud-replica';
  const active = recording.enabled === true && !cloud;
  const liveTitle = $('live-title');
  liveTitle.lastChild.textContent = cloud ? 'Workshop snapshot' : 'Workshop now';
  $('recording-status').textContent = cloud ? `Archive snapshot · ${formatTime(data.snapshot_at)}` : active ? 'Passive recording active' : recording.error ? 'Recorder needs attention' : 'Recorder paused';
  $('live-dot').className = `status-dot ${active ? 'active' : 'warning'}`;
  $('recorder-mode').textContent = cloud ? 'Private archive replica' : active ? `Low-resolution archive${recording.fps ? ` · ${recording.fps} fps` : ''}` : 'Not recording';
  $('event-count').textContent = (data.summary?.events ?? state.events.length).toLocaleString();
  $('clip-count').textContent = (data.summary?.clips ?? state.recordings.length).toLocaleString();
  const storage = data.storage || {};
  $('storage-usage').textContent = storage.bytes == null ? 'Not reported' : `${bytes(storage.bytes)}${storage.budget_bytes ? ` / ${bytes(storage.budget_bytes)}` : ''}`;
  $('access-label').textContent = data.mode === 'local' ? 'Local journal' : 'Private journal';
  const high = data.high_resolution || {};
  $('capture-note').textContent = high.enabled ? `Higher-resolution event capture enabled. ${high.reason || ''} Source timestamps and gaps are retained.` : `Preview-resolution recording. ${high.reason || 'Higher-resolution event capture is not available.'} Source timestamps and gaps are retained.`;
  const warnings = [...(Array.isArray(data.warnings) ? data.warnings : [])];
  if (cloud) warnings.unshift('This hosted view is a saved archive snapshot, not a live robot connection. Camera and recorder state reflect the snapshot time.');
  if (recording.error) warnings.push(recording.error);
  if (Number(recording.gaps) > 0 || Array.isArray(recording.gaps) && recording.gaps.length > 0) warnings.push(`${typeof recording.gaps === 'number' ? recording.gaps : recording.gaps.length} recording gap${recording.gaps === 1 ? '' : 's'} reported. Review the recording metadata for source coverage.`);
  $('status-warnings').replaceChildren(...[...new Set(warnings.map(scalar))].filter(Boolean).map(w => node('div', 'notice', w)));
  for (const camera of cameras) {
    const index = Number(camera.id);
    if (index !== 0 && index !== 1) continue;
    const p = state.preview[index];
    if (!p.sourceAt && camera.captured_at) p.sourceAt = camera.captured_at;
    if (camera.sequence != null) p.sequence = camera.sequence;
  }
  updateCameraAges();
}

async function updatePreview(index) {
  const p = state.preview[index];
  if (p.fetching || document.hidden || state.status?.mode === 'cloud-replica' && p.url && p.snapshotAt === state.status.snapshot_at) return;
  p.fetching = true;
  try {
    const response = await fetch(`/api/preview/${index}.jpg`, { cache: 'no-store', credentials: 'same-origin' });
    if (!response.ok) throw new Error(`Preview unavailable (${response.status})`);
    const captured = response.headers.get('X-Frame-Captured-Unix');
    p.sourceAt = captured && Number.isFinite(Number(captured)) && Number(captured) > 0 ? Number(captured) : null;
    p.sequence = response.headers.get('X-Frame-Sequence');
    const blob = await response.blob();
    if (!blob.type.startsWith('image/')) throw new Error('Preview did not contain an image');
    const url = URL.createObjectURL(blob);
    const image = $(`camera-${index}`);
    const previous = p.url;
    image.onload = () => {
      $(`camera-resolution-${index}`).textContent = `${image.naturalWidth} × ${image.naturalHeight}`;
      if (previous) URL.revokeObjectURL(previous);
    };
    image.src = url;
    p.url = url;
    p.snapshotAt = state.status?.snapshot_at;
    p.error = null;
  } catch (error) { p.error = error.message; }
  finally { p.fetching = false; updateCameraAges(); }
}
function updateCameraAges() {
  state.preview.forEach((p, i) => {
    const captured = timestamp(p.sourceAt);
    const age = (Date.now() - captured) / 1000;
    const cloud = state.status?.mode === 'cloud-replica';
    const stale = !Number.isFinite(age) || age > 5 || age < -2 || Boolean(p.error);
    const container = $(`camera-${i}`).parentElement;
    container.classList.toggle('stale', stale);
    $(`camera-time-${i}`).textContent = Number.isFinite(captured) ? `Captured ${clockTime.format(captured)}` : 'Source time unavailable';
    $(`camera-age-${i}`).textContent = Number.isFinite(age) ? age < -2 ? 'Clock mismatch' : `${Math.max(0, age).toFixed(1)}s old` : 'Not synchronized';
    const label = $(`camera-state-${i}`);
    label.hidden = !stale && !cloud;
    label.textContent = cloud && p.url ? 'Saved snapshot · not a live camera view' : p.error || (Number.isFinite(captured) ? 'Preview is stale · last captured frame shown' : 'Waiting for a frame with a source timestamp');
  });
}

function filteredEvents() {
  const query = $('search').value.trim().toLowerCase();
  const env = $('environment-filter').value;
  const status = $('status-filter').value;
  return state.events.filter(event => (!env || event.environment === env) && (!status || event.status === status) && (!query || [event.title, event.summary, event.hypothesis, event.action, event.expected, event.observed, event.correction, ...(event.tags || []), ...(event.evidence || []).map(e => `${e.label || ''} ${e.path || ''}`)].join(' ').toLowerCase().includes(query)));
}
function renderEvents() {
  const events = filteredEvents();
  $('filtered-count').textContent = `${events.length} ${events.length === 1 ? 'event' : 'events'}${events.length !== state.events.length ? ` of ${state.events.length}` : ''}`;
  if (state.selected && !events.some(e => e.id === state.selected)) state.selected = null;
  if (!state.selected && events.length) state.selected = events[0].id;
  const cards = events.map(event => {
    const card = node('button', `event-card${event.id === state.selected ? ' active' : ''}`);
    card.type = 'button';
    card.setAttribute('aria-pressed', String(event.id === state.selected));
    card.dataset.id = event.id;
    const top = node('div', 'card-top');
    const time = node('time', '', formatTime(event.occurred_at, shortTime));
    if (event.occurred_at) time.dateTime = String(event.occurred_at);
    top.append(badge(event.environment), time);
    card.append(top, node('h3', '', event.title || 'Untitled observation'), node('p', '', event.summary || event.observed || 'No summary recorded.'));
    const bottom = node('div', 'card-bottom');
    bottom.append(outcome(event.status), node('span', 'media-count', event.media?.length ? `${event.media.length} ${event.media.length === 1 ? 'recording' : 'recordings'}` : event.kind || 'Observation'));
    card.append(bottom);
    card.addEventListener('click', () => selectEvent(event.id, true));
    return card;
  });
  $('event-list').replaceChildren(...(cards.length ? cards : [node('div', 'empty-state', state.events.length ? 'No events match these filters.' : 'No events yet. New experiment summaries will appear here automatically.')]));
  const selected = events.find(e => e.id === state.selected);
  const detail = $('event-detail');
  if (selected && detail.dataset.eventVersion !== `${selected.id}:${JSON.stringify(selected)}`) renderDetail(selected);
  if (!selected) { detail.dataset.eventVersion = ''; detail.replaceChildren(node('div', 'empty-state', 'Select an event after adjusting the filters.')); }
}
function selectEvent(id, userAction) {
  state.selected = id;
  if (userAction) history.replaceState(null, '', `#event=${encodeURIComponent(id)}`);
  renderEvents();
  if (userAction && matchMedia('(max-width:720px)').matches) $('event-detail').scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth', block: 'start' });
}
function renderDetail(event) {
  const detail = $('event-detail');
  detail.dataset.eventVersion = `${event.id}:${JSON.stringify(event)}`;
  const generation = ++state.detailGeneration;
  const header = node('header', 'detail-header');
  const meta = node('div', 'detail-meta');
  const time = node('time', '', formatTime(event.occurred_at));
  if (event.occurred_at) time.dateTime = String(event.occurred_at);
  meta.append(badge(event.environment), outcome(event.status), time);
  header.append(meta, node('h3', '', event.title || 'Untitled observation'));
  if (event.summary) header.append(node('p', 'detail-summary', scalar(event.summary)));
  if (event.tags?.length) { const tags = node('div', 'detail-tags'); tags.append(...event.tags.map(t => node('span', 'tag', scalar(t)))); header.append(tags); }
  const decisions = node('dl', 'decision-log');
  const fields = [['hypothesis', 'Hypothesis'], ['action', 'Chosen action'], ['expected', 'Expected'], ['observed', 'Observed'], ['correction', 'Correction']];
  for (const [key, label] of fields) {
    const row = node('div', `decision-row ${key === 'observed' ? 'result' : key}`);
    row.append(node('dt', '', label), node('dd', '', scalar(event[key]) || 'Not recorded.'));
    decisions.append(row);
  }
  detail.replaceChildren(header);
  const retrospective = event.summary_basis === 'retrospective' || event.retrospective === true || (event.evidence || []).some(e => String(e.path || '').startsWith('/assets/imported/'));
  if (retrospective) { const note = node('div', 'summary-provenance', 'Retrospective evidence summary. Hypothesis and expected outcome are reconstructed from saved artifacts, not verbatim contemporaneous statements.'); detail.append(note); }
  if (event.timestamp_basis) detail.append(node('div', 'timestamp-basis', `Event time basis: ${event.timestamp_basis}`));
  detail.append(decisions);
  if (event.status === 'planned' || event.environment === 'planned') { const note = node('div', 'detail-section'); note.append(node('p', 'sync-status warning', 'This is a planned action. It is not evidence of a completed physical result.')); detail.append(note); }
  const media = Array.isArray(event.media) ? event.media : [];
  const clipStatus = event.clip_status;
  if (clipStatus?.queued === false || clipStatus?.queued === true && !media.some(item => item.notable)) {
    const clipNote = node('div', 'clip-status');
    clipNote.append(node('strong', '', 'Event clip'), node('p', '', clipStatus.queued === false
      ? clipStatus.reason || 'The event clip was not queued; no reason was supplied.'
      : `Preparing an event clip with ${clipStatus.lead_in_seconds ?? 5}s of lead-in and ${clipStatus.aftermath_seconds ?? 10}s of aftermath. It has not been saved yet.`));
    detail.append(clipNote);
  }
  if (media.length) renderMediaSection(detail, event, media, generation);
  else { const note = node('div', 'detail-section'); note.append(node('h4', '', 'Recording'), node('p', 'sync-status', 'No finalized recording is linked to this event. Absence of a recording does not establish a result.')); detail.append(note); }
  const evidenceSection = node('div', 'detail-section');
  const disclosure = node('details', 'evidence-details');
  disclosure.append(node('summary', '', `Source evidence · ${(event.evidence || []).length} ${(event.evidence || []).length === 1 ? 'reference' : 'references'}`));
  const evidenceList = node('ul', 'evidence-list');
  for (const evidence of event.evidence || []) {
    const item = node('li');
    item.append(node('span', 'evidence-label', evidence.label || 'Source artifact'));
    const url = safeURL(evidence.url) || (String(evidence.path || '').startsWith('/assets/') ? safeURL(evidence.path) : null);
    if (url) { const a = node('a', 'evidence-label', 'Open evidence'); a.href = url; a.target = '_blank'; a.rel = 'noopener'; item.append(a); }
    if (evidence.source_path || evidence.path) item.append(node('code', '', evidence.source_path || evidence.path));
    if (evidence.sha256) item.append(node('code', 'hash', `SHA-256 ${evidence.sha256}`));
    if (evidence.note) item.append(node('code', '', evidence.note));
    evidenceList.append(item);
  }
  if (!(event.evidence || []).length) evidenceList.append(node('li', 'muted', 'No source references provided.'));
  disclosure.append(evidenceList);
  evidenceSection.append(disclosure);
  detail.append(evidenceSection, node('div', 'detail-footnote', `Event ${event.id} · Public decision summary grounded in the linked evidence.`));
}

function renderMediaSection(parent, event, media, generation) {
  const section = node('section', 'detail-section');
  section.append(node('h4', '', 'Recording & telemetry'), node('p', 'section-caption', 'Seek the recording to inspect the closest source-time telemetry.'));
  const selector = node('div', 'media-selector');
  const viewer = node('div');
  let mediaGeneration = 0;
  const buttons = media.map((item, index) => {
    const button = node('button', '', item.label || `Recording ${index + 1}`);
    button.type = 'button';
    button.addEventListener('click', () => choose(index));
    selector.append(button);
    return button;
  });
  section.append(selector, viewer);
  parent.append(section);
  function choose(index) {
    buttons.forEach((button, i) => { button.classList.toggle('active', i === index); button.setAttribute('aria-pressed', String(i === index)); });
    const current = ++mediaGeneration;
    const isCurrent = () => generation === state.detailGeneration && current === mediaGeneration;
    mountPlayer(viewer, media[index], event, isCurrent);
  }
  choose(0);
}
function normalizeFrames(data) {
  const source = Array.isArray(data) ? data : data?.frames || [];
  return source.map(f => ({ ...f, videoTime: Number(f.video_time_seconds ?? f.offset_seconds), sourceTime: timestamp(f.captured_at ?? f.captured_unix) })).filter(f => Number.isFinite(f.videoTime)).sort((a, b) => a.videoTime - b.videoTime);
}
function normalizeSamples(data) {
  const source = Array.isArray(data) ? data : data?.samples || [];
  return source.map(s => ({ ...s, sourceTime: timestamp(s.source_at) })).filter(s => Number.isFinite(s.sourceTime)).sort((a, b) => a.sourceTime - b.sourceTime);
}
function nearest(items, target, key) {
  if (!items.length || !Number.isFinite(target)) return null;
  let lo = 0; let hi = items.length - 1;
  while (lo < hi) { const mid = Math.floor((lo + hi) / 2); if (items[mid][key] < target) lo = mid + 1; else hi = mid; }
  return lo > 0 && Math.abs(items[lo - 1][key] - target) <= Math.abs(items[lo][key] - target) ? items[lo - 1] : items[lo];
}
function frameAtOrBefore(frames, videoTime) {
  if (!frames.length || !Number.isFinite(videoTime)) return null;
  let lo = 0; let hi = frames.length;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (frames[mid].videoTime <= videoTime) lo = mid + 1;
    else hi = mid;
  }
  return lo ? frames[lo - 1] : null;
}
function sensorTime(sample, sensor) {
  const source = sample?.[`${sensor}_source_at`] ?? sample?.[`${sensor}_t_unix`] ?? sample?.sourceTime;
  return timestamp(source);
}
function appendGaps(container, gaps) {
  if (!Array.isArray(gaps) || !gaps.length) return;
  const list = node('ul', 'gap-list');
  for (const gap of gaps.slice(0, 20)) list.append(node('li', '', `${gap.reason || 'Recording gap'}${gap.start_at ? ` · ${formatTime(gap.start_at)}` : ''}${gap.duration_seconds != null ? ` · ${duration(gap.duration_seconds)}` : ''}${gap.end_at && !gap.duration_seconds ? ` to ${formatTime(gap.end_at)}` : ''}`));
  if (gaps.length > 20) list.append(node('li', '', `${gaps.length - 20} more gaps are recorded in the frame manifest.`));
  container.append(list);
}
async function mountPlayer(container, media, event, isCurrent) {
  container.replaceChildren();
  const video = node('video', 'video-player');
  video.controls = true; video.preload = 'metadata'; video.playsInline = true;
  const url = safeURL(media.url);
  if (!url) { container.append(node('div', 'empty-state', 'No local recording URL is available.')); return; }
  video.src = url;
  const meta = node('div', 'video-meta');
  const resolution = node('span', '', media.width && media.height ? `${media.width} × ${media.height} · ${duration(media.duration_seconds)}` : `Resolution unavailable · ${duration(media.duration_seconds)}`);
  const open = node('a', '', 'Open recording'); open.href = url; open.target = '_blank'; open.rel = 'noopener';
  meta.append(resolution, open);
  const sync = node('p', 'sync-status', 'Loading source-time alignment…');
  const metrics = node('div', 'telemetry-values');
  const telemetryFields = [['voltage', 'Voltage', 'V'], ['current_ma', 'Max servo current', 'mA'], ['max_temp_c', 'Max temperature', '°C']];
  const values = {};
  for (const [key, label, unit] of telemetryFields) { const box = node('div', 'telemetry-metric'); const strong = node('strong', '', '—'); values[key] = strong; box.append(node('span', '', label), strong); metrics.append(box); }
  const source = node('p', 'telemetry-source', 'No synchronized telemetry sample selected.');
  const gapsContainer = node('div');
  container.append(video, meta, sync, metrics, source, gapsContainer);
  let frames = []; let samples = normalizeSamples(event.telemetry); let frameState = media.frames_url ? 'loading' : 'absent'; let telemetryError = ''; let frameError = ''; let gaps = media.gaps || [];
  video.addEventListener('loadedmetadata', () => {
    if (video.videoWidth && video.videoHeight) resolution.textContent = `${video.videoWidth} × ${video.videoHeight} · ${duration(video.duration)}`;
    synchronize();
  });
  video.addEventListener('error', () => { sync.className = 'sync-status warning'; sync.textContent = 'This recording could not be loaded. Its source reference remains in the evidence record.'; });
  video.addEventListener('timeupdate', synchronize);
  video.addEventListener('seeked', synchronize);
  function synchronize() {
    if (!isCurrent()) return;
    let sourceAt = NaN; let description = '';
    if (frames.length) {
      const frame = frameAtOrBefore(frames, video.currentTime);
      sourceAt = frame?.sourceTime ?? NaN;
      description = Number.isFinite(sourceAt) ? `Source frame · ${formatTime(sourceAt)}${frame.sequence != null ? ` · sequence ${frame.sequence}` : ''}` : 'This video frame has no source capture timestamp. Synchronization is unavailable.';
    } else if (frameState === 'loading') description = 'Loading source frame timestamps…';
    else if (frameState === 'failed' || frameState === 'empty') description = frameError || 'Frame manifest has no timestamped frames. Synchronization is unavailable.';
    else if (Number.isFinite(timestamp(media.start_at))) { sourceAt = timestamp(media.start_at) + video.currentTime * 1000; description = `Approximate alignment from recording start · ${formatTime(sourceAt)}. No per-frame timestamps.`; }
    else description = 'Source capture time was not recorded. Playback is available; telemetry is not synchronized.';
    const inGap = gaps.find(g => sourceAt >= timestamp(g.start_at) && sourceAt <= timestamp(g.end_at));
    if (inGap) description += ` · ${inGap.reason || 'Recording gap'}`;
    sync.textContent = description;
    sync.className = `sync-status${!Number.isFinite(sourceAt) || inGap || !frames.length ? ' warning' : ''}`;
    const sample = nearest(samples, sourceAt, 'sourceTime');
    const difference = sample ? Math.abs(sample.sourceTime - sourceAt) / 1000 : Infinity;
    const usable = sample && difference <= 3 && !inGap;
    const healthAt = sensorTime(sample, 'health');
    const imuAt = sensorTime(sample, 'imu');
    const healthFresh = usable && Number.isFinite(healthAt) && Math.abs(healthAt - sourceAt) <= 3000;
    const imuFresh = usable && Number.isFinite(imuAt) && Math.abs(imuAt - sourceAt) <= 3000;
    for (const [key, , unit] of telemetryFields) {
      const value = healthFresh ? Number(sample[key]) : NaN;
      const valid = healthFresh && sample[key] != null && Number.isFinite(value);
      values[key].replaceChildren(document.createTextNode(valid ? `${value.toFixed(key === 'voltage' ? 2 : key === 'max_temp_c' ? 1 : 0)} ` : '—'));
      if (valid) values[key].append(node('small', '', unit));
    }
    let sampleDescription = samples.length && Number.isFinite(sourceAt)
      ? `No telemetry within 3s of this frame${sample ? ` (nearest ${difference.toFixed(1)}s away)` : ''}.`
      : 'No synchronized telemetry is available for this recording.';
    if (usable) {
      const parts = [`Telemetry ${formatTime(sample.sourceTime)} · ${difference.toFixed(2)}s from video source`];
      if (!healthFresh) parts.push('Health measurements stale; values withheld.');
      if (sample.roll_deg != null || sample.pitch_deg != null) {
        const angle = value => value != null && Number.isFinite(Number(value)) ? `${Number(value).toFixed(1)}°` : '—';
        parts.push(imuFresh ? `Roll ${angle(sample.roll_deg)} / pitch ${angle(sample.pitch_deg)}` : 'IMU measurements stale; orientation withheld.');
      }
      sampleDescription = parts.join(' · ');
    }
    source.textContent = telemetryError || sampleDescription;
  }
  synchronize();
  const tasks = [];
  if (safeURL(media.frames_url)) tasks.push(api(media.frames_url).then(data => { frames = normalizeFrames(data); frameState = frames.length ? 'ready' : 'empty'; gaps = Array.isArray(data.gaps) ? data.gaps : gaps; }).catch(error => { frameState = 'failed'; frameError = `Frame timestamps unavailable: ${error.message}`; }));
  else if (media.frames_url) { frameState = 'failed'; frameError = 'Frame manifest is not available through this journal.'; }
  const telemetryURL = safeURL(media.telemetry_url) || safeURL(event.telemetry_url) || (event.id ? `/api/events/${encodeURIComponent(event.id)}/telemetry` : null);
  if (telemetryURL) tasks.push(api(telemetryURL).then(data => { samples = normalizeSamples(data); }).catch(error => { telemetryError = `Telemetry unavailable: ${error.message}`; }));
  await Promise.all(tasks);
  if (!isCurrent()) return;
  gapsContainer.replaceChildren(); appendGaps(gapsContainer, gaps); synchronize();
}

function renderRecordings() {
  if ([...$('recordings-grid').querySelectorAll('video')].some(v => !v.paused && !v.ended)) return;
  const filter = $('camera-filter').value;
  const recordings = state.recordings.filter(r => !filter || String(r.camera) === filter);
  const cards = recordings.slice(0, state.recordingLimit).map(recording => {
    const card = node('article', 'recording-card');
    const url = safeURL(recording.url);
    if (url) { const video = node('video', 'video-player'); video.src = url; video.controls = true; video.playsInline = true; video.preload = 'none'; video.addEventListener('ended', renderRecordings); card.append(video); }
    const body = node('div', 'recording-body');
    if (recording.notable) body.append(node('span', 'preserved', 'PRESERVED EVENT CLIP'));
    body.append(node('h3', '', recording.label || recording.id || 'Recording'));
    const meta = node('div', 'recording-meta');
    meta.append(node('span', '', recording.camera === 0 || String(recording.camera) === '0' ? 'Close view' : recording.camera === 1 || String(recording.camera) === '1' ? 'Overhead' : 'Camera not recorded'), node('span', '', recording.width && recording.height ? `${recording.width} × ${recording.height}` : 'Resolution unavailable'), node('span', '', duration(recording.duration_seconds)));
    body.append(meta, node('p', 'sync-status', formatTime(recording.start_at)));
    if (!recording.start_at) body.append(node('p', 'sync-status warning', 'Source start time unavailable; do not infer synchronization from file time.'));
    if (recording.event_id) { const link = node('a', 'inline-link', 'Review experiment context'); link.href = `#event=${encodeURIComponent(recording.event_id)}`; link.addEventListener('click', e => { e.preventDefault(); switchTab('timeline'); $('search').value = ''; $('environment-filter').value = ''; $('status-filter').value = ''; selectEvent(recording.event_id, true); $('journal').scrollIntoView({ block: 'start' }); }); body.append(link); }
    appendGaps(body, recording.gaps);
    card.append(body);
    return card;
  });
  if (recordings.length > state.recordingLimit) { const more = node('button', 'load-more', `Show more recordings (${recordings.length - state.recordingLimit} remaining)`); more.type = 'button'; more.addEventListener('click', () => { state.recordingLimit += 24; renderRecordings(); }); cards.push(more); }
  $('recordings-grid').replaceChildren(...(cards.length ? cards : [node('div', 'empty-state', 'No finalized recordings match this camera. Recording segments appear here as they finish.')]));
}
function switchTab(name) {
  for (const item of ['timeline', 'recordings']) { const active = item === name; $(`${item}-tab`).setAttribute('aria-selected', String(active)); $(`${item}-tab`).tabIndex = active ? 0 : -1; $(`${item}-panel`).hidden = !active; }
}
let refreshing = false;
async function refresh(all = false) {
  if (refreshing) return;
  refreshing = true;
  try {
    const requests = [api('/api/status')];
    if (all) requests.push(api('/api/events'), api('/api/recordings'));
    const results = await Promise.allSettled(requests);
    if (results[0].status === 'fulfilled') renderStatus(results[0].value);
    if (all && results[1].status === 'fulfilled') { const events = results[1].value.events || []; const version = JSON.stringify(events); if (version !== state.eventVersion) { state.eventVersion = version; state.events = [...events].sort((a, b) => (timestamp(b.occurred_at) || 0) - (timestamp(a.occurred_at) || 0)); renderEvents(); } }
    if (all && results[2].status === 'fulfilled') { const recordings = results[2].value.recordings || []; if (JSON.stringify(recordings) !== JSON.stringify(state.recordings)) { state.recordings = recordings; renderRecordings(); } else if (!recordings.length) renderRecordings(); }
    const errors = results.filter(r => r.status === 'rejected').map(r => r.reason.message);
    showConnection(errors.length ? `${errors[0]} Previously loaded records remain visible; live status may be out of date.` : '');
  } finally { refreshing = false; }
}

for (const id of ['search', 'environment-filter', 'status-filter']) $(id).addEventListener(id === 'search' ? 'input' : 'change', renderEvents);
$('camera-filter').addEventListener('change', () => { state.recordingLimit = 24; for (const video of $('recordings-grid').querySelectorAll('video')) video.pause(); renderRecordings(); });
for (const tab of ['timeline', 'recordings']) {
  $(`${tab}-tab`).addEventListener('click', () => switchTab(tab));
  $(`${tab}-tab`).addEventListener('keydown', event => { if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') { event.preventDefault(); const next = tab === 'timeline' ? 'recordings' : 'timeline'; switchTab(next); $(`${next}-tab`).focus(); } });
}
$('contract-button').addEventListener('click', async () => { $('contract-dialog').showModal(); try { $('contract-content').textContent = JSON.stringify(await api('/api/manifest'), null, 2); } catch (error) { $('contract-content').textContent = error.message; } });
$('close-contract').addEventListener('click', () => $('contract-dialog').close());
$('contract-dialog').addEventListener('click', event => { if (event.target === $('contract-dialog')) { const rect = $('contract-dialog').getBoundingClientRect(); if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) $('contract-dialog').close(); } });
const hashMatch = location.hash.match(/^#event=(.+)$/);
if (hashMatch) { try { state.selected = decodeURIComponent(hashMatch[1]); } catch { /* An invalid URL fragment does not affect the journal. */ } }
refresh(true);
updatePreview(0); updatePreview(1);
let refreshCycle = 0;
setInterval(() => { if (!document.hidden) refresh(++refreshCycle % 3 === 0); }, 5000);
setInterval(() => { updatePreview(0); updatePreview(1); }, 2000);
setInterval(updateCameraAges, 1000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(true); updatePreview(0); updatePreview(1); } });
