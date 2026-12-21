'use strict';

const $ = id => document.getElementById(id);

const state = {
  config: { version: 1, frames: [] },
  frameStatus: {},
  queues: {},
  serverOffsetMinutes: 0,
  view: 'studio',
  token: '',
  panels: {},
  profiles: {},
  source: null,
  image: null,
  rotation: 0,
  zoom: 1,
  x: 0.5,
  y: 0.5,
  job: null,
  busy: false,
  checkingBattery: false,
  drag: null,
};

const canvas = $('crop-canvas');
const ctx = canvas.getContext('2d');
const rotated = document.createElement('canvas');

const frame = () => state.config.frames.find(item => item.id === $('frame-select').value);
const panelFor = screen => state.panels[screen] || Object.values(state.panels)[0];
const fit = () => document.querySelector('input[name=fit]:checked').value;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

function notify(message, kind = '') {
  $('status').textContent = message;
  $('status').className = kind;
}

function showFrameNotice(message, kind = '') {
  $('frame-notice-text').textContent = message;
  $('frame-notice').className = kind ? `frame-notice ${kind}` : 'frame-notice';
  $('frame-notice').hidden = false;
}

function hideFrameNotice() {
  $('frame-notice').hidden = true;
}

function showQueueBanner(message, kind = '') {
  $('queue-banner-text').textContent = message;
  $('queue-banner').className = kind ? `queue-banner ${kind}` : 'queue-banner';
  $('queue-banner').hidden = false;
}

function hideQueueBanner() {
  $('queue-banner').hidden = true;
}

function formatWakeTime(isoString) {
  const ts = Date.parse(isoString);
  if (!Number.isFinite(ts)) {
    return isoString;
  }
  const dt = new Date(ts);
  const now = new Date();
  const timeStr = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' }).format(dt);
  const sameDay = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
  const tomorrow = new Date(now);
  tomorrow.setDate(now.getDate() + 1);
  if (sameDay(dt, now)) {
    return `today ${timeStr}`;
  }
  if (sameDay(dt, tomorrow)) {
    return `tomorrow ${timeStr}`;
  }
  const dayStr = new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric', month: 'short' }).format(dt);
  return `${dayStr}, ${timeStr}`;
}

function formatWakeRow(isoString) {
  const ts = Date.parse(isoString);
  if (!Number.isFinite(ts)) {
    return { label: isoString, rel: '' };
  }
  const dt = new Date(ts);
  const label = new Intl.DateTimeFormat(undefined, {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  }).format(dt);
  const diffMin = Math.max(0, Math.round((ts - Date.now()) / 60000));
  let rel;
  if (diffMin < 60) {
    rel = diffMin <= 1 ? 'soon' : `in ${diffMin}m`;
  } else if (diffMin < 1440) {
    rel = `in ${Math.round(diffMin / 60)}h`;
  } else {
    rel = `in ${Math.round(diffMin / 1440)}d`;
  }
  return { label, rel };
}

function formatOffsetDelta(schedule) {
  const frameOff = schedule?.frame_offset_minutes;
  const srvOff = schedule?.server_offset_minutes ?? state.serverOffsetMinutes;
  if (typeof frameOff !== 'number' || typeof srvOff !== 'number') {
    return '—';
  }
  const diff = frameOff - srvOff;
  if (diff === 0) {
    return '0h · local';
  }
  const sign = diff > 0 ? '+' : '−';
  const abs = Math.abs(diff);
  const h = Math.floor(abs / 60);
  const m = abs % 60;
  return `${sign}${h}h${m ? String(m).padStart(2, '0') : ''} · auto`;
}

function activeQueue() {
  const f = frame();
  if (!f) {
    return { items: [], schedule: null };
  }
  if (!state.queues[f.id]) {
    state.queues[f.id] = {
      items: [],
      schedule: {
        enabled: false,
        mode: 'fixed',
        times: ['08:00'],
        weekdays: ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'],
        interval_minutes: 1440,
        pending_sync: false,
        synced_at: null,
        sync_error: null,
        firmware_version: null,
        next_wakes: [],
      },
    };
  }
  return state.queues[f.id];
}

function setView(view) {
  state.view = view;
  $('studio-view').hidden = view !== 'studio';
  $('queue-view').hidden = view !== 'queue';
  $('tab-studio').classList.toggle('active', view === 'studio');
  $('tab-queue').classList.toggle('active', view === 'queue');
  $('wakes-popover').hidden = true;
  $('sync-badge').setAttribute('aria-expanded', 'false');
  if (view === 'queue') {
    renderQueueView(true);
    refreshLiveState();
  }
  refreshControls();
}

const MAX_WAKE_TIMES = 4;

function getScheduleTimeInputs() {
  return [...$('sched-times').querySelectorAll('input[type=time]')];
}

function updateAddTimeButton() {
  const enabled = $('sched-enabled').checked;
  const inputs = getScheduleTimeInputs();
  const hasEmpty = inputs.some(inp => !inp.value);
  const btn = $('add-sched-time');
  btn.hidden = inputs.length >= MAX_WAKE_TIMES;
  btn.disabled = state.busy || !enabled || !frame() || hasEmpty || inputs.length >= MAX_WAKE_TIMES;
  btn.title = hasEmpty ? 'Fill in the current wake time before adding another' : `Add another daily wake time (up to ${MAX_WAKE_TIMES})`;
}

function renderScheduleTimes(times) {
  const list = $('sched-times');
  list.replaceChildren();
  const values = Array.isArray(times) && times.length ? times.slice(0, MAX_WAKE_TIMES) : ['08:00'];
  const showRemove = values.length > 1;
  values.forEach((value, idx) => {
    const row = document.createElement('div');
    row.className = 'time-row';
    const inp = document.createElement('input');
    inp.type = 'time';
    inp.required = true;
    inp.value = value || '';
    inp.setAttribute('aria-label', `Wake time ${idx + 1}`);
    inp.oninput = () => updateAddTimeButton();
    row.append(inp);
    if (showRemove) {
      const del = document.createElement('button');
      del.type = 'button';
      del.className = 'time-remove';
      del.textContent = '×';
      del.title = 'Remove wake time';
      del.setAttribute('aria-label', `Remove wake time ${idx + 1}`);
      del.onclick = () => {
        const current = getScheduleTimeInputs().map(el => el.value);
        current.splice(idx, 1);
        renderScheduleTimes(current.length ? current : ['08:00']);
        updateScheduleControlsState();
      };
      row.append(del);
    }
    list.append(row);
  });
  updateAddTimeButton();
}

function updateScheduleControlsState() {
  const enabled = $('sched-enabled').checked;
  const mode = document.querySelector('input[name=sched-mode]:checked').value;
  $('sched-controls').classList.toggle('is-disabled', !enabled);
  $('sched-fixed').hidden = mode !== 'fixed';
  $('sched-interval-wrap').hidden = mode !== 'interval';
  for (const el of $('sched-controls').querySelectorAll('input, select, button')) {
    el.disabled = state.busy || !enabled || !frame();
  }
  updateAddTimeButton();
}

function renderQueueView(syncForm = true) {
  const f = frame();
  const queue = activeQueue();
  $('queue-tab-count').textContent = String(queue.items.length);
  if (!f) {
    $('queue-eyebrow').textContent = 'QUEUED FOR YOUR FRAME';
    $('queue-list').replaceChildren();
    return;
  }
  $('queue-eyebrow').textContent = `QUEUED FOR ${f.name.toUpperCase()}`;

  const sched = queue.schedule;
  if (syncForm) {
    $('sched-enabled').checked = Boolean(sched.enabled);
    const modeRadio = document.querySelector(`input[name=sched-mode][value="${sched.mode === 'interval' ? 'interval' : 'fixed'}"]`);
    if (modeRadio) {
      modeRadio.checked = true;
    }
    renderScheduleTimes(sched.times && sched.times.length ? sched.times : ['08:00']);
    $('sched-interval').value = String(sched.interval_minutes || 1440);
    const activeDays = new Set(sched.weekdays || []);
    for (const btn of $('sched-days').querySelectorAll('.day-btn')) {
      const on = activeDays.has(btn.dataset.day);
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-pressed', String(on));
    }
    updateScheduleControlsState();
  }

  const badge = $('sync-badge');
  const wakes = (sched.next_wakes || []).filter(w => Date.parse(w) > Date.now() - 120000);
  $('sync-schedule').hidden = !sched.pending_sync || sched.sync_error === 'firmware_too_old';

  if (sched.sync_error === 'firmware_too_old') {
    badge.className = 'sync-badge error';
    badge.textContent = sched.firmware_version
      ? `● Firmware ${sched.firmware_version} unsupported`
      : '● Firmware update required';
    $('wakes-popover').hidden = true;
  } else if (sched.pending_sync) {
    badge.className = 'sync-badge pending';
    badge.textContent = sched.synced_at ? '● Pending sync' : '● Pending initial sync';
    $('wakes-popover').hidden = true;
  } else if (sched.enabled) {
    badge.className = 'sync-badge';
    badge.textContent = wakes.length
      ? `● Synced · Next wake ${formatWakeTime(wakes[0])} ▾`
      : '● Synced · Active';
    const ul = $('wakes-list');
    ul.replaceChildren();
    wakes.slice(0, 5).forEach((iso, idx) => {
      const { label, rel } = formatWakeRow(iso);
      const li = document.createElement('li');
      const left = document.createElement('span');
      left.textContent = label;
      const right = document.createElement('span');
      right.textContent = idx === 0 ? 'Next' : rel;
      li.append(left, right);
      ul.append(li);
    });
    $('wakes-offset').textContent = formatOffsetDelta(sched);
  } else {
    badge.className = 'sync-badge off';
    badge.textContent = '○ Schedule off';
    $('wakes-popover').hidden = true;
  }

  // Up next header (consistent across all states)
  const totalBytes = queue.items.reduce((sum, it) => sum + (it.bytes || 0), 0);
  const summary = $('queue-summary');
  summary.replaceChildren();
  const titleStrong = document.createElement('strong');
  titleStrong.textContent = 'Up next';
  const countLabel = queue.items.length === 0
    ? ' · 0 images'
    : ` · ${queue.items.length} ${queue.items.length === 1 ? 'image' : 'images'} (${(totalBytes / 1000000).toFixed(2)} MB)`;
  summary.append(titleStrong, countLabel);

  const sendNextBtn = $('send-next-now');
  sendNextBtn.disabled = state.busy || queue.items.length === 0;
  sendNextBtn.title = queue.items.length === 0
    ? 'Add an image to the queue first'
    : 'Send the Next image immediately (frame must be awake)';

  // Discrete notice if the last scheduled wake failed to deliver
  const deliveryErr = sched.last_delivery_error;
  if (deliveryErr && deliveryErr.message) {
    const ago = formatAge(deliveryErr.at, false);
    const what = deliveryErr.item_name ? ` ("${deliveryErr.item_name}")` : '';
    $('delivery-error-text').textContent = `Last scheduled send${what} failed (${ago}): ${deliveryErr.message}`;
    $('delivery-error').hidden = false;
  } else {
    $('delivery-error').hidden = true;
  }

  // Queue items or empty state
  const listEl = $('queue-list');
  listEl.replaceChildren();
  if (!queue.items.length) {
    const empty = document.createElement('div');
    empty.className = 'queue-empty';
    const h3 = document.createElement('h3');
    h3.textContent = 'No images queued yet.';
    const p = document.createElement('p');
    p.textContent = 'Convert a photo in Studio, then click Add to queue to line it up for the next wake.';
    empty.append(h3, p);
    if (sched.enabled && sched.sync_error !== 'firmware_too_old') {
      const note = document.createElement('div');
      note.className = 'queue-empty-note';
      note.textContent =
        `Scheduled wake is still active on ${f.name}. Stillroom will skip uploading while the queue is empty — add an image, or disable Scheduled wake to save battery.`;
      empty.append(note);
    }
    listEl.append(empty);
    return;
  }

  queue.items.forEach((item, idx) => {
    const card = document.createElement('div');
    card.className = 'queue-item';

    const img = document.createElement('img');
    img.className = 'queue-thumb';
    img.src = item.preview;
    img.alt = item.name;

    const info = document.createElement('div');
    info.className = 'queue-item-info';

    const title = document.createElement('div');
    title.className = 'queue-item-title';
    const nameSpan = document.createElement('span');
    nameSpan.className = 'queue-item-name';
    nameSpan.textContent = item.name;
    title.append(nameSpan);
    if (idx === 0) {
      const nextBadge = document.createElement('span');
      nextBadge.className = 'next-badge';
      nextBadge.textContent = 'Next';
      title.append(nextBadge);
    }

    const meta = document.createElement('div');
    meta.className = 'queue-item-meta';
    const mb = ((item.bytes || 0) / 1000000).toFixed(2);
    const retention = item.keep ? 'Stays in carousel' : 'Removed after sending';
    meta.textContent = `Added ${formatAge(item.added_at, true)} · ${mb} MB · ${retention}`;
    info.append(title, meta);

    const controls = document.createElement('div');
    controls.className = 'queue-item-controls';

    const modeBtn = document.createElement('button');
    modeBtn.type = 'button';
    modeBtn.className = `mode-pill ${item.keep ? 'keep' : 'once'}`;
    modeBtn.textContent = item.keep ? '↻ Keep' : '1× Once';
    modeBtn.title = item.keep
      ? 'Keep in carousel (click to switch to Once)'
      : 'One-time send (click to switch to Keep)';
    modeBtn.disabled = state.busy;
    modeBtn.onclick = () => runQueueAction('toggle', { item_id: item.id, keep: !item.keep });

    const btnGroup = document.createElement('div');
    btnGroup.className = 'queue-btn-group';

    const upBtn = document.createElement('button');
    upBtn.type = 'button';
    upBtn.className = 'mini-btn';
    upBtn.textContent = '↑';
    upBtn.title = 'Move up';
    upBtn.setAttribute('aria-label', 'Move up');
    upBtn.disabled = state.busy || idx === 0;
    upBtn.onclick = () => runQueueAction('move', { item_id: item.id, direction: 'up' });

    const downBtn = document.createElement('button');
    downBtn.type = 'button';
    downBtn.className = 'mini-btn';
    downBtn.textContent = '↓';
    downBtn.title = 'Move down';
    downBtn.setAttribute('aria-label', 'Move down');
    downBtn.disabled = state.busy || idx === queue.items.length - 1;
    downBtn.onclick = () => runQueueAction('move', { item_id: item.id, direction: 'down' });

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'mini-btn danger';
    delBtn.textContent = '✕';
    delBtn.title = 'Remove from queue';
    delBtn.setAttribute('aria-label', 'Remove from queue');
    delBtn.disabled = state.busy;
    delBtn.onclick = () => runQueueAction('remove', { item_id: item.id });

    btnGroup.append(upBtn, downBtn, delBtn);
    controls.append(modeBtn, btnGroup);
    card.append(img, info, controls);
    listEl.append(card);
  });
}

async function runQueueAction(action, payload) {
  const f = frame();
  if (!f || state.busy) {
    return;
  }
  setBusy(true);
  try {
    const result = await api(`/api/frames/${encodeURIComponent(f.id)}/queue/${action}`, payload);
    if (result.queue) {
      state.queues[f.id] = result.queue;
    }
    if (result.battery_status) {
      state.frameStatus[f.id] = result.battery_status;
      renderBattery();
    }
    if (result.message) {
      showQueueBanner(result.message, result.ok === false ? 'warn' : 'success');
    }
    renderQueueView(false);
  } catch (error) {
    showQueueBanner(error.message, 'error');
  } finally {
    setBusy(false);
  }
}

function formatAge(isoString, compact = false) {
  const timestamp = Date.parse(isoString);
  if (!Number.isFinite(timestamp)) {
    return compact ? '—' : 'unknown time';
  }
  const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (seconds < 60) {
    return compact ? 'now' : 'just now';
  }
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) {
    return compact ? `${minutes}m ago` : `${minutes} ${minutes === 1 ? 'minute' : 'minutes'} ago`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    return compact ? `${hours}h ago` : `${hours} ${hours === 1 ? 'hour' : 'hours'} ago`;
  }
  const days = Math.floor(hours / 24);
  if (days < 30) {
    return compact ? `${days}d ago` : `${days} ${days === 1 ? 'day' : 'days'} ago`;
  }
  const months = Math.floor(days / 30);
  if (months < 12) {
    return compact ? `${months}mo ago` : `${months} ${months === 1 ? 'month' : 'months'} ago`;
  }
  const years = Math.floor(days / 365);
  return compact ? `${years}y ago` : `${years} ${years === 1 ? 'year' : 'years'} ago`;
}

function formatExactDate(isoString) {
  const timestamp = Date.parse(isoString);
  if (!Number.isFinite(timestamp)) {
    return '';
  }
  try {
    return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(timestamp));
  } catch {
    return isoString;
  }
}

function batterySvg(battery) {
  if (!battery) {
    return (
      '<svg width="20" height="11" viewBox="0 0 22 12" fill="none" aria-hidden="true">' +
      '<rect x="0.75" y="1" width="18" height="10" rx="2.2" stroke="currentColor" stroke-width="1.3" stroke-dasharray="2 2"/>' +
      '<path d="M20.5 4.2v3.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>' +
      '</svg>'
    );
  }
  const pct = clamp(Number(battery.percent), 0, 100);
  const fillWidth = Math.max(1.5, (14 * pct) / 100);
  const fillColor = battery.charging === true ? '#416346' : (pct <= 20 ? '#a53829' : '#416346');
  const bolt = battery.charging === true
    ? '<path d="M10.5 2.1L7.6 6.3h2.2l-.6 3.6 3-4.2H10l.5-3.6z" fill="#fffdfa"/>'
    : '';
  return (
    '<svg width="20" height="11" viewBox="0 0 22 12" fill="none" aria-hidden="true">' +
    '<rect x="0.75" y="1" width="18" height="10" rx="2.2" stroke="currentColor" stroke-width="1.25"/>' +
    `<rect x="2.75" y="3" width="${fillWidth.toFixed(1)}" height="6" rx="1" fill="${fillColor}"/>` +
    '<path d="M20.5 4.2v3.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>' +
    bolt +
    '</svg>'
  );
}

function renderBattery() {
  const f = frame();
  const pill = $('battery-pill');
  if (!f) {
    pill.hidden = true;
    return;
  }
  pill.hidden = false;
  const entry = state.frameStatus[f.id] || null;
  const battery = entry?.battery || null;
  const isCharging = battery?.charging === true;
  const isLow = Boolean(battery) && !isCharging && battery.percent <= 20;

  pill.classList.toggle('is-unknown', !battery);
  pill.classList.toggle('is-charging', isCharging);
  pill.classList.toggle('is-low', isLow);

  $('battery-icon').innerHTML = batterySvg(battery);
  const readout = $('battery-readout');
  readout.replaceChildren();

  if (!battery) {
    const label = document.createElement('span');
    label.className = 'battery-age';
    label.textContent = 'Battery —';
    readout.append(label);
    pill.title = 'Battery not checked yet. Tap your frame to wake it, then click refresh.';
  } else {
    const pct = document.createElement('span');
    pct.className = 'battery-pct';
    pct.textContent = `${Number(battery.percent)}%`;
    const age = document.createElement('span');
    age.className = 'battery-age';
    age.textContent = ` · ${formatAge(entry.checked_at, true)}`;
    readout.append(pct, age);

    const exact = formatExactDate(entry.checked_at);
    const fullAge = formatAge(entry.checked_at, false);
    const chargeText = isCharging ? ' (charging)' : '';
    pill.title = `${Number(battery.percent)}%${chargeText} — checked ${fullAge}${exact ? ` (${exact})` : ''}`;
  }

  $('refresh-battery').classList.toggle('spinning', state.checkingBattery);
  $('refresh-battery').disabled = state.busy || state.checkingBattery;
}

function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => {});
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.append(ta);
  ta.select();
  try {
    document.execCommand('copy');
  } catch {}
  ta.remove();
  return Promise.resolve();
}

const API_ID_SVG =
  '<svg width="16" height="12" viewBox="0 0 16 12" fill="none">' +
  '<path d="M5.2 2.5L1.8 6l3.4 3.5M10.8 2.5L14.2 6l-3.4 3.5M9.1 1.6L6.9 10.4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';

function renderManagerStatus(statusEl, frameId) {
  statusEl.replaceChildren();
  const entry = frameId ? state.frameStatus[frameId] : null;
  const battery = entry?.battery || null;
  const isCharging = battery?.charging === true;
  const isLow = Boolean(battery) && !isCharging && battery.percent <= 20;

  statusEl.classList.toggle('is-low', isLow);
  statusEl.classList.toggle('is-charging', isCharging);

  if (frameId) {
    const apiLine = document.createElement('div');
    apiLine.className = 'frame-meta-line';

    const apiIcon = document.createElement('span');
    apiIcon.className = 'frame-meta-icon';
    apiIcon.setAttribute('aria-hidden', 'true');
    apiIcon.innerHTML = API_ID_SVG;

    const apiBody = document.createElement('span');
    apiBody.className = 'frame-row-api';
    const label = document.createElement('span');
    label.textContent = 'API ID:';
    const code = document.createElement('code');
    code.textContent = frameId;
    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'text-button';
    copyBtn.textContent = 'Copy';
    copyBtn.title = 'Copy frame API ID for scripts and curl';
    copyBtn.onclick = () => {
      copyText(frameId);
      copyBtn.textContent = 'Copied';
      setTimeout(() => {
        copyBtn.textContent = 'Copy';
      }, 1500);
    };
    apiBody.append(label, code, copyBtn);
    apiLine.append(apiIcon, apiBody);
    statusEl.append(apiLine);
  }

  const batteryLine = document.createElement('div');
  batteryLine.className = 'frame-meta-line';

  const icon = document.createElement('span');
  icon.className = 'frame-meta-icon battery-icon';
  icon.setAttribute('aria-hidden', 'true');
  icon.innerHTML = batterySvg(battery);
  batteryLine.append(icon);

  const text = document.createElement('span');
  if (!battery) {
    text.textContent = 'Battery not checked yet';
  } else {
    const pct = document.createElement('strong');
    pct.textContent = `${Number(battery.percent)}%`;
    const exact = formatExactDate(entry.checked_at);
    const fullAge = formatAge(entry.checked_at, false);
    text.append(
      'Last known battery: ',
      pct,
      isCharging ? ' · charging' : '',
      ` · checked ${fullAge}`,
      exact ? ` (${exact})` : ''
    );
  }
  batteryLine.append(text);
  statusEl.append(batteryLine);
}

async function api(path, body, extra = {}) {
  const options = body === undefined
    ? {}
    : {
        method: 'POST',
        headers: { 'X-Studio-Token': state.token, ...extra },
        body: body instanceof File ? body : JSON.stringify(body),
      };
  if (body !== undefined && !(body instanceof File)) {
    options.headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, options);
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error('The local application did not respond. Check that gui.py is still running.');
  }
  if (!response.ok) {
    throw new Error(data.error || 'Request failed.');
  }
  return data;
}

function refreshControls() {
  document.querySelectorAll('button, select, input').forEach(el => {
    el.disabled = state.busy;
  });
  $('refresh-battery').disabled = state.busy || state.checkingBattery || !frame();
  $('convert').disabled = state.busy || !state.source || !frame() || !$('frame-manager').hidden;
  $('send').disabled = state.busy || !state.job || !$('frame-manager').hidden;
  $('add-to-queue').disabled = state.busy || !state.job || !$('frame-manager').hidden;
  $('save-schedule').disabled = state.busy || !frame();
  $('sync-schedule').disabled = state.busy || !frame();
  $('send-next-now').disabled = state.busy || !frame() || activeQueue().items.length === 0;
  updateScheduleControlsState();

  const crop = fit() === 'crop';
  const backgroundAvailable = Boolean(state.source) && (!crop || state.source.transparent);
  $('background').disabled = state.busy || !backgroundAvailable;
  $('background-color').disabled = state.busy || !backgroundAvailable || $('background').value !== 'solid';
  $('background-angle').disabled = state.busy || !backgroundAvailable || $('background').value !== 'gradient';
  $('background-solid').classList.toggle('inactive-control', $('background-color').disabled);
  $('background-gradient').classList.toggle('inactive-control', $('background-angle').disabled);
  $('background-help').textContent = !state.source
    ? 'Choose an image to adjust its background.'
    : !backgroundAvailable
      ? 'This opaque image fills the frame. Choose Letterbox to reveal a background.'
      : 'One background fills transparent areas and the space around the image. Gradient direction: 0° right, 90° down.';

  canvas.classList.toggle('can-crop', crop && !state.busy && Boolean(state.source));
  canvas.setAttribute(
    'aria-label',
    crop
      ? 'Crop preview. Drag to reposition; use arrow keys to move the image.'
      : 'Letterbox preview. The whole image stays centred.'
  );
  $('zoom').disabled = state.busy || !crop || !state.source;
  $('reset-crop').disabled = state.busy || !crop || !state.source;
  $('rotate-left').disabled = $('rotate-right').disabled = state.busy || !state.source;
  $('fit-help').textContent = crop
    ? 'Fill the frame. Trim the edges.'
    : 'Keep the whole image. Fill the remaining space with your background.';
  $('crop-hint').textContent = crop
    ? 'Drag the image to reframe it. Scroll to zoom. Arrow keys also work.'
    : 'The whole image stays centred. Zoom is available in Crop mode.';
  $('busy-progress').hidden = !state.busy;
}

function setBusy(value) {
  state.busy = value;
  refreshControls();
}

function invalidate(message = 'Settings changed. Convert to update the preview.') {
  state.job = null;
  $('result-link').hidden = true;
  $('result-placeholder').hidden = false;
  $('download-bin').hidden = true;
  $('result-description').textContent = 'Your converted image will appear here, in the orientation of your frame.';
  $('send').innerHTML = 'Send to frame <span>↗</span>';
  if (state.source) {
    notify(message);
  }
  refreshControls();
}

function dimensions() {
  const f = frame();
  const panel = panelFor(f?.screen);
  const base = panel ? [panel.width, panel.height] : [1200, 1600];
  return f?.orientation === 'landscape' ? [base[1], base[0]] : base;
}

function geometry() {
  const [w, h] = dimensions();
  const swap = state.rotation % 180 !== 0;
  const iw = swap ? state.source.height : state.source.width;
  const ih = swap ? state.source.width : state.source.height;
  const cw = Math.min(iw, (ih * w) / h) / state.zoom;
  const ch = (cw * h) / w;
  return {
    iw,
    ih,
    cw,
    ch,
    left: (iw - cw) * state.x,
    top: (ih - ch) * state.y,
  };
}

function prepareRotated() {
  if (!state.image) {
    return;
  }
  const img = state.image;
  const swap = state.rotation % 180 !== 0;
  rotated.width = swap ? img.naturalHeight : img.naturalWidth;
  rotated.height = swap ? img.naturalWidth : img.naturalHeight;
  const r = rotated.getContext('2d');
  r.translate(rotated.width / 2, rotated.height / 2);
  r.rotate((state.rotation * Math.PI) / 180);
  r.drawImage(img, -img.naturalWidth / 2, -img.naturalHeight / 2);
}

function paintBackground(x, y, width, height) {
  if (!state.source) {
    return;
  }
  ctx.fillStyle = $('background-color').value;
  if ($('background').value === 'gradient') {
    const angle = (Number($('background-angle').value) * Math.PI) / 180;
    const dx = Math.cos(angle);
    const dy = Math.sin(angle);
    const span = Math.abs(dx) * width + Math.abs(dy) * height;
    const cx = x + width / 2;
    const cy = y + height / 2;
    const gradient = ctx.createLinearGradient(
      cx - (dx * span) / 2,
      cy - (dy * span) / 2,
      cx + (dx * span) / 2,
      cy + (dy * span) / 2
    );
    state.source.background_colors.forEach((color, i) => gradient.addColorStop(i, color));
    ctx.fillStyle = gradient;
  }
  ctx.fillRect(x, y, width, height);
}

function draw() {
  if (!state.image) {
    return;
  }
  const [w, h] = dimensions();
  canvas.width = Math.round((760 * w) / Math.max(w, h));
  canvas.height = Math.round((760 * h) / Math.max(w, h));
  paintBackground(0, 0, canvas.width, canvas.height);

  const g = geometry();
  if (fit() === 'crop') {
    ctx.drawImage(
      rotated,
      (g.left / g.iw) * rotated.width,
      (g.top / g.ih) * rotated.height,
      (g.cw / g.iw) * rotated.width,
      (g.ch / g.ih) * rotated.height,
      0,
      0,
      canvas.width,
      canvas.height
    );
  } else {
    const scale = Math.min(w / g.iw, h / g.ih);
    const pw = Math.max(1, Math.round(g.iw * scale));
    const ph = Math.max(1, Math.round(g.ih * scale));
    ctx.drawImage(
      rotated,
      (Math.floor((w - pw) / 2) / w) * canvas.width,
      (Math.floor((h - ph) / 2) / h) * canvas.height,
      (pw / w) * canvas.width,
      (ph / h) * canvas.height
    );
  }

  if (state.drag) {
    ctx.strokeStyle = 'rgba(255,255,255,.5)';
    ctx.lineWidth = 1;
    for (let i = 1; i < 3; i++) {
      ctx.beginPath();
      ctx.moveTo((canvas.width * i) / 3, 0);
      ctx.lineTo((canvas.width * i) / 3, canvas.height);
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(0, (canvas.height * i) / 3);
      ctx.lineTo(canvas.width, (canvas.height * i) / 3);
      ctx.stroke();
    }
  }

  $('zoom').value = state.zoom;
  $('zoom-value').textContent = state.zoom.toFixed(2) + '×';
}

function resetCrop() {
  state.zoom = 1;
  state.x = 0.5;
  state.y = 0.5;
  draw();
}

function selectedFrameChanged() {
  const f = frame();
  $('frame-name-width').textContent = f?.name || 'Add your first frame';
  if (f) {
    const [w, h] = dimensions();
    const panel = panelFor(f.screen);
    const label = panel ? panel.short_label : f.screen;
    $('frame-details').textContent = `${label} · ${f.orientation} · ${w} × ${h} · ${f.host}`;
  } else {
    $('frame-details').textContent = 'Add a frame to set the size and orientation.';
  }
  try {
    localStorage.setItem('fraimic-frame', f?.id || '');
  } catch {}
  hideFrameNotice();
  hideQueueBanner();
  renderBattery();
  renderQueueView();
  resetCrop();
  invalidate();
  refreshControls();
}

function renderFrames(selected) {
  const select = $('frame-select');
  select.replaceChildren();
  if (!state.config.frames.length) {
    select.add(new Option('Add your first frame', ''));
  }
  for (const f of state.config.frames) {
    select.add(new Option(f.name, f.id));
  }
  if (state.config.frames.some(f => f.id === selected)) {
    select.value = selected;
  }
  selectedFrameChanged();
}

function addFrameRow(item = {}) {
  const wrapper = document.createElement('div');
  wrapper.className = 'frame-item';

  const row = document.createElement('div');
  row.className = 'frame-row';
  row.dataset.id = item.id || '';
  // This template is fixed; names, hosts and panel labels are assigned via DOM APIs, never HTML.
  row.innerHTML =
    '<label>Friendly name<input name="name" type="text" maxlength="100" placeholder="Living room" required></label>' +
    '<label>Hostname / IP<input name="host" type="text" placeholder="fraimic.local" required></label>' +
    '<label>Panel<select name="screen"></select></label>' +
    '<label>Orientation<select name="orientation"><option value="portrait">Portrait</option><option value="landscape">Landscape</option></select></label>' +
    '<button class="text-button remove-frame" aria-label="Remove frame">Remove</button>';

  const screenSelect = row.querySelector('[name=screen]');
  for (const [key, panel] of Object.entries(state.panels)) {
    screenSelect.add(new Option(`${panel.short_label} · ${panel.width}×${panel.height}`, key));
  }

  for (const key of ['name', 'host', 'screen', 'orientation']) {
    if (item[key]) {
      row.querySelector(`[name=${key}]`).value = item[key];
    }
  }

  row.querySelector('.remove-frame').onclick = () => {
    wrapper.remove();
    invalidate();
  };
  row.addEventListener('input', () => invalidate());

  if (item.id) {
    const statusLine = document.createElement('div');
    statusLine.className = 'frame-row-status';
    renderManagerStatus(statusLine, item.id);
    row.append(statusLine);
  }

  wrapper.append(row);
  $('frame-list').append(wrapper);
}

function openManager() {
  $('frame-list').replaceChildren();
  state.config.frames.forEach(addFrameRow);
  if (!state.config.frames.length) {
    addFrameRow();
  }
  $('frame-manager').hidden = false;
  invalidate();
  $('frame-list').querySelector('input')?.focus();
}

$('manage-frames').onclick = openManager;
$('close-manager').onclick = () => {
  $('frame-manager').hidden = true;
  refreshControls();
};
$('add-frame').onclick = () => addFrameRow();

$('save-frames').onclick = async () => {
  const frames = [...document.querySelectorAll('.frame-row')].map(row => {
    const item = { id: row.dataset.id };
    for (const key of ['name', 'host', 'screen', 'orientation']) {
      item[key] = row.querySelector(`[name=${key}]`).value.trim();
    }
    return item;
  });
  for (const input of $('frame-list').querySelectorAll('input')) {
    if (!input.reportValidity()) {
      return;
    }
  }
  const selected = $('frame-select').value;
  setBusy(true);
  try {
    state.config = await api('/api/config', { version: 1, frames });
    const validIds = new Set(state.config.frames.map(f => f.id));
    for (const id of Object.keys(state.frameStatus)) {
      if (!validIds.has(id)) {
        delete state.frameStatus[id];
      }
    }
    for (const id of Object.keys(state.queues)) {
      if (!validIds.has(id)) {
        delete state.queues[id];
      }
    }
    $('frame-manager').hidden = true;
    renderFrames(selected);
    notify('Frames saved. Choose a photo to begin.', 'success');
  } catch (error) {
    notify(error.message, 'error');
  } finally {
    setBusy(false);
  }
};

$('frame-select').onchange = selectedFrameChanged;
$('dismiss-frame-notice').onclick = hideFrameNotice;
$('dismiss-queue-banner').onclick = hideQueueBanner;
$('tab-studio').onclick = () => setView('studio');
$('tab-queue').onclick = () => setView('queue');

$('sync-badge').onclick = event => {
  event.stopPropagation();
  const sched = activeQueue().schedule;
  const hasWakes = sched && sched.enabled && !sched.pending_sync && sched.sync_error !== 'firmware_too_old' && (sched.next_wakes || []).length > 0;
  if (!hasWakes) {
    return;
  }
  const open = $('wakes-popover').hidden;
  $('wakes-popover').hidden = !open;
  $('sync-badge').setAttribute('aria-expanded', String(open));
};

document.addEventListener('click', event => {
  if (!$('wakes-popover').hidden && !event.target.closest('.sync-wrap')) {
    $('wakes-popover').hidden = true;
    $('sync-badge').setAttribute('aria-expanded', 'false');
  }
});

$('sched-enabled').onchange = updateScheduleControlsState;
for (const radio of document.querySelectorAll('input[name=sched-mode]')) {
  radio.onchange = updateScheduleControlsState;
}
$('add-sched-time').onclick = () => {
  const current = getScheduleTimeInputs().map(el => el.value);
  if (current.length >= MAX_WAKE_TIMES || current.some(v => !v)) {
    return;
  }
  current.push('');
  renderScheduleTimes(current);
  updateScheduleControlsState();
  const inputs = getScheduleTimeInputs();
  inputs[inputs.length - 1]?.focus();
};
for (const btn of $('sched-days').querySelectorAll('.day-btn')) {
  btn.onclick = () => {
    const on = !btn.classList.contains('on');
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-pressed', String(on));
  };
}

$('save-schedule').onclick = async () => {
  const f = frame();
  if (!f || state.busy) {
    return;
  }
  const enabled = $('sched-enabled').checked;
  const mode = document.querySelector('input[name=sched-mode]:checked').value;
  const timeInputs = getScheduleTimeInputs();
  const rawTimes = timeInputs.map(el => el.value.trim());
  if (enabled && mode === 'fixed') {
    const emptyIdx = rawTimes.findIndex(v => !v);
    if (emptyIdx !== -1) {
      showQueueBanner('Fill in every wake time or remove empty rows before saving.', 'error');
      timeInputs[emptyIdx]?.focus();
      return;
    }
  }
  const times = rawTimes.filter(Boolean);
  const weekdays = [...$('sched-days').querySelectorAll('.day-btn.on')].map(b => b.dataset.day);
  const payload = {
    enabled,
    mode,
    times: times.length ? times : ['08:00'],
    weekdays,
    interval_minutes: Number($('sched-interval').value),
  };
  setBusy(true);
  hideQueueBanner();
  try {
    const result = await api(`/api/frames/${encodeURIComponent(f.id)}/schedule`, payload);
    if (result.queue) {
      state.queues[f.id] = result.queue;
    }
    if (result.battery_status) {
      state.frameStatus[f.id] = result.battery_status;
      renderBattery();
    }
    renderQueueView(true);
    const kind = result.ok ? 'success' : (result.reason === 'firmware_too_old' ? 'error' : 'warn');
    showQueueBanner(result.message, kind);
  } catch (error) {
    showQueueBanner(error.message, 'error');
  } finally {
    setBusy(false);
  }
};

$('sync-schedule').onclick = async () => {
  const f = frame();
  if (!f || state.busy) {
    return;
  }
  setBusy(true);
  hideQueueBanner();
  try {
    const result = await api(`/api/frames/${encodeURIComponent(f.id)}/schedule/sync`, {});
    if (result.queue) {
      state.queues[f.id] = result.queue;
    }
    if (result.battery_status) {
      state.frameStatus[f.id] = result.battery_status;
      renderBattery();
    }
    renderQueueView();
    const kind = result.ok ? 'success' : (result.reason === 'firmware_too_old' ? 'error' : 'warn');
    showQueueBanner(result.message, kind);
  } catch (error) {
    showQueueBanner(error.message, 'error');
  } finally {
    setBusy(false);
  }
};

$('send-next-now').onclick = () => runQueueAction('send-next', {});
$('dismiss-delivery-error').onclick = () => runQueueAction('dismiss-error', {});

$('add-to-queue').onclick = async () => {
  const f = frame();
  if (!f || !state.job || state.busy) {
    return;
  }
  setBusy(true);
  try {
    const result = await api(`/api/frames/${encodeURIComponent(f.id)}/queue`, {
      job_id: state.job.id,
      keep: true,
      front: false,
    });
    if (result.queue) {
      state.queues[f.id] = result.queue;
    }
    renderQueueView();
    const sched = activeQueue().schedule;
    const wakes = (sched?.next_wakes || []).filter(w => Date.parse(w) > Date.now() - 120000);
    if (sched?.enabled && !sched.pending_sync && wakes.length) {
      notify(`Added to ${f.name}’s queue (position ${result.position}). Next wake: ${formatWakeTime(wakes[0])}.`, 'success');
    } else if (sched?.enabled && sched.pending_sync) {
      notify(`Added to ${f.name}’s queue (position ${result.position}). Open the Queue tab to sync the wake schedule with your frame.`, 'success');
    } else {
      notify(`Added to ${f.name}’s queue (position ${result.position}). Scheduled wake is off — open the Queue tab to set a schedule.`, 'success');
    }
  } catch (error) {
    notify(error.message, 'error');
  } finally {
    setBusy(false);
  }
};
$('refresh-battery').onclick = async () => {
  const f = frame();
  if (!f || state.busy || state.checkingBattery) {
    return;
  }
  state.checkingBattery = true;
  hideFrameNotice();
  renderBattery();
  try {
    const result = await api('/api/frames/' + encodeURIComponent(f.id) + '/battery', {});
    if (result.status) {
      state.frameStatus[result.frame_id] = result.status;
    }
    if (frame()?.id === result.frame_id) {
      if (result.ok) {
        showFrameNotice(result.message, 'success');
      } else if (result.status) {
        showFrameNotice(`${result.message} Keeping the last known reading.`, 'warn');
      } else {
        showFrameNotice(result.message, 'warn');
      }
    }
  } catch (error) {
    if (frame()?.id === f.id) {
      showFrameNotice(error.message, 'error');
    }
  } finally {
    state.checkingBattery = false;
    renderBattery();
  }
};

const chooseFile = () => {
  if (!state.busy) {
    $('file-input').click();
  }
};
$('drop-zone').onclick = chooseFile;
$('replace-image').onclick = chooseFile;
$('drop-zone').onkeydown = event => {
  if (['Enter', ' '].includes(event.key)) {
    event.preventDefault();
    chooseFile();
  }
};
$('file-input').onchange = event => {
  if (event.target.files[0]) {
    loadFile(event.target.files[0]);
  }
  event.target.value = '';
};

async function loadFile(file) {
  if (state.busy) {
    return;
  }
  if (file.size > 60 * 1024 * 1024) {
    notify('Please choose an image smaller than 60 MB.', 'error');
    return;
  }
  invalidate();
  setBusy(true);
  notify('Opening your image…');
  try {
    const source = await api('/api/images', file, {
      'X-Filename': encodeURIComponent(file.name),
      'Content-Type': 'application/octet-stream',
    });
    const image = new Image();
    image.src = source.url;
    await image.decode();

    state.source = source;
    state.image = image;
    state.rotation = 0;
    prepareRotated();
    resetCrop();

    $('drop-zone').hidden = true;
    $('editor').hidden = false;
    $('image-name').textContent = source.name;
    $('image-size').textContent = `${source.width} × ${source.height}`;
    draw();
    notify(
      frame()
        ? 'Reframe your photo, then convert to see the six-colour result.'
        : 'Image ready. Add a frame to continue.'
    );
  } catch (error) {
    notify(error.message, 'error');
  } finally {
    setBusy(false);
  }
}

const editorPanel = document.querySelector('.editor-panel');
window.addEventListener('dragover', event => {
  event.preventDefault();
});
window.addEventListener('drop', event => {
  event.preventDefault();
});
editorPanel.addEventListener('dragover', event => {
  event.preventDefault();
  if (!state.busy) {
    editorPanel.classList.add('dragging');
  }
});
editorPanel.addEventListener('dragleave', event => {
  if (!editorPanel.contains(event.relatedTarget)) {
    editorPanel.classList.remove('dragging');
  }
});
editorPanel.addEventListener('drop', event => {
  event.preventDefault();
  editorPanel.classList.remove('dragging');
  if (event.dataTransfer.files.length !== 1) {
    notify('Drop one image at a time.', 'error');
  } else {
    loadFile(event.dataTransfer.files[0]);
  }
});

function rotate(delta) {
  if (state.busy || !state.image) {
    return;
  }
  state.rotation = (state.rotation + delta + 360) % 360;
  prepareRotated();
  resetCrop();
  invalidate();
}

$('rotate-left').onclick = () => rotate(-90);
$('rotate-right').onclick = () => rotate(90);
$('reset-crop').onclick = () => {
  resetCrop();
  invalidate();
};
$('zoom').oninput = () => {
  state.zoom = Number($('zoom').value);
  draw();
  invalidate();
};

for (const radio of document.querySelectorAll('input[name=fit]')) {
  radio.onchange = () => {
    draw();
    invalidate();
  };
}
$('dither').onchange = () => invalidate();

function applyProfile() {
  const profile = state.profiles[$('profile').value];
  if (!profile) {
    return;
  }
  $('profile-help').textContent = profile.description;
  for (const key of ['brightness', 'contrast', 'saturation']) {
    $(key).value = profile[key];
    $(`${key}-value`).textContent = profile[key].toFixed(2);
  }
  invalidate('Colour look changed. Convert to see the result.');
}

$('profile').onchange = applyProfile;
for (const key of ['brightness', 'contrast', 'saturation']) {
  $(key).oninput = () => {
    $(`${key}-value`).textContent = Number($(key).value).toFixed(2);
    invalidate();
  };
}

for (const id of ['background', 'background-color', 'background-angle']) {
  $(id).oninput = () => {
    $('background-angle-value').textContent = $('background-angle').value + '°';
    draw();
    invalidate();
  };
}

canvas.addEventListener('pointerdown', event => {
  if (state.busy || fit() !== 'crop' || !state.source) {
    return;
  }
  const rect = canvas.getBoundingClientRect();
  state.drag = {
    px: event.clientX,
    py: event.clientY,
    x: state.x,
    y: state.y,
    rect,
    g: geometry(),
  };
  canvas.setPointerCapture(event.pointerId);
  draw();
});

canvas.addEventListener('pointermove', event => {
  const d = state.drag;
  if (!d) {
    return;
  }
  state.x = clamp(
    d.x - (((event.clientX - d.px) / d.rect.width) * d.g.cw) / Math.max(0.001, d.g.iw - d.g.cw),
    0,
    1
  );
  state.y = clamp(
    d.y - (((event.clientY - d.py) / d.rect.height) * d.g.ch) / Math.max(0.001, d.g.ih - d.g.ch),
    0,
    1
  );
  draw();
  invalidate();
});

for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
  canvas.addEventListener(name, () => {
    state.drag = null;
    draw();
  });
}

canvas.addEventListener(
  'wheel',
  event => {
    if (state.busy || fit() !== 'crop' || !state.source) {
      return;
    }
    event.preventDefault();
    state.zoom = clamp(state.zoom - event.deltaY * 0.002, 1, 4);
    draw();
    invalidate();
  },
  { passive: false }
);

canvas.addEventListener('keydown', event => {
  if (state.busy || fit() !== 'crop' || !state.source) {
    return;
  }
  const step = event.shiftKey ? 0.1 : 0.025;
  if (event.key === 'ArrowLeft') {
    state.x = clamp(state.x + step, 0, 1);
  } else if (event.key === 'ArrowRight') {
    state.x = clamp(state.x - step, 0, 1);
  } else if (event.key === 'ArrowUp') {
    state.y = clamp(state.y + step, 0, 1);
  } else if (event.key === 'ArrowDown') {
    state.y = clamp(state.y - step, 0, 1);
  } else {
    return;
  }
  event.preventDefault();
  draw();
  invalidate();
});

function settings() {
  return {
    background: $('background').value,
    background_color: $('background-color').value,
    background_angle: Number($('background-angle').value),
    profile: $('profile').value,
    fit: fit(),
    dither: $('dither').value,
    rotation: state.rotation,
    zoom: state.zoom,
    x: state.x,
    y: state.y,
    brightness: Number($('brightness').value),
    contrast: Number($('contrast').value),
    saturation: Number($('saturation').value),
  };
}

async function waitForJob(job) {
  while (['converting', 'sending'].includes(job.status)) {
    await new Promise(resolve => setTimeout(resolve, 600));
    job = await api('/api/jobs/' + job.id);
  }
  return job;
}

$('convert').onclick = async () => {
  if (!frame() || !state.source || state.busy) {
    return;
  }
  invalidate();
  setBusy(true);
  notify(
    $('dither').value === 'fs'
      ? 'Converting your photo into six display colours…'
      : 'Converting your photo… This method can take a few minutes.'
  );
  try {
    let job = await api('/api/convert', {
      frame_id: frame().id,
      source_id: state.source.id,
      settings: settings(),
    });
    job = await waitForJob(job);
    if (job.status !== 'ready') {
      throw new Error(job.message);
    }
    $('result-image').src = job.preview;
    await $('result-image').decode();
    state.job = job;
    $('result-link').href = job.preview;
    $('result-link').hidden = false;
    $('result-placeholder').hidden = true;
    $('download-bin').href = job.bin;
    $('download-bin').hidden = false;
    $('result-description').textContent =
      `${job.frame.name} · ${job.frame.orientation} · ${state.profiles[job.settings.profile].label} · ${(job.bytes / 1000000).toFixed(2)} MB. The actual BIN, shown upright.`;
    notify(job.message, 'success');
    $('result-link').closest('section').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (error) {
    notify(error.message, 'error');
  } finally {
    setBusy(false);
  }
};

$('send').onclick = async () => {
  if (!state.job || state.busy) {
    return;
  }
  setBusy(true);
  notify('Sending to ' + frame().name + '…');
  try {
    let job = await api('/api/send', {
      job_id: state.job.id,
      frame_id: frame().id,
    });
    job = await waitForJob(job);
    state.job = job;
    if (job.status !== 'sent') {
      throw new Error(job.message);
    }
    if (job.frame_status) {
      state.frameStatus[job.frame.id] = job.frame_status;
      renderBattery();
    }
    if (job.queue) {
      state.queues[job.frame.id] = job.queue;
      renderQueueView();
    }
    notify(job.message, 'success');
    $('send').innerHTML = 'Send again <span>↗</span>';
  } catch (error) {
    notify(error.message, 'error');
  } finally {
    setBusy(false);
  }
};

(async () => {
  try {
    const data = await api('/api/state');
    state.config = data.config;
    state.frameStatus = data.frame_status || {};
    state.queues = data.queues || {};
    state.serverOffsetMinutes = data.server_offset_minutes ?? 0;
    state.token = data.token;
    state.panels = data.panels;
    state.profiles = data.profiles;

    $('dither').replaceChildren(
      ...Object.entries(data.dithers).map(([key, d]) => {
        const option = new Option(d.label + (d.available ? '' : ' · not installed'), key);
        option.disabled = !d.available;
        return option;
      })
    );
    $('dither').value = data.default_dither;
    const explainDither = () => {
      $('dither-help').textContent = data.dithers[$('dither').value].description;
    };
    $('dither').addEventListener('change', explainDither);
    explainDither();

    $('profile').replaceChildren(
      ...Object.entries(data.profiles).map(([key, p]) => new Option(p.label, key))
    );
    $('profile').value = data.default_profile;
    applyProfile();
    $('config-path').textContent = data.config_path;

    let selected;
    try {
      selected = localStorage.getItem('fraimic-frame');
    } catch {}
    renderFrames(selected);
    if (!state.config.frames.length) {
      openManager();
    }
    if (!data.heic) {
      notify('JPG and PNG are ready. Install pillow-heif to enable HEIC.');
    }
  } catch (error) {
    notify(error.message, 'error');
  }
})();

// Refresh queue items, next-wake badge and battery from the local server only (zero frame polling),
// without touching any in-progress edits in the left-hand schedule form.
async function refreshLiveState() {
  if (state.busy || state.checkingBattery || document.hidden) {
    return;
  }
  try {
    const data = await api('/api/state');
    if (data.token) {
      state.token = data.token;
    }
    if (data.frame_status) {
      state.frameStatus = data.frame_status;
    }
    if (data.queues) {
      state.queues = data.queues;
    }
    renderBattery();
    renderQueueView(false);
  } catch {
    // Ignore transient local polling errors silently.
  }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && state.view === 'queue') {
    refreshLiveState();
  }
});

// Keep relative timestamps fresh while the page stays open, and refresh queue state every 30s when visible.
setInterval(() => {
  renderBattery();
  if (state.view === 'queue') {
    refreshLiveState();
  }
}, 30000);
