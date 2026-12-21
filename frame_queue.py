"""Persistent per-frame image queue and wake schedule storage (no external dependencies).

Each frame has a directory under <root>/<frame_id>/ containing:
- queue.json: ordered items (items[0] is always Next) and schedule settings/state
- <item_id>.bin: ready-to-upload panel binary
- <item_id>.png: upright preview thumbnail

Keep items rotate to the end after sending; Once items are deleted after sending.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import tempfile
from threading import RLock
import uuid

from frame_api import MAX_WAKE_TIMES, VALID_INTERVAL_MINUTES, VALID_WEEKDAYS

MAX_QUEUE_ITEMS = 50


def utc_now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def write_json_atomic(path, payload, prefix='.stillroom-'):
    """Write JSON via temporary file + atomic replace to avoid partial writes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        'w',
        dir=path.parent,
        prefix=prefix,
        suffix='.json',
        delete=False,
        encoding='utf-8',
    ) as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write('\n')
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def default_schedule():
    return {
        'enabled': False,
        'mode': 'fixed',
        'times': ['08:00'],
        'weekdays': list(VALID_WEEKDAYS),
        'interval_minutes': 1440,
        'pending_sync': False,
        'synced_at': None,
        'sync_error': None,
        'firmware_version': None,
        'server_offset_minutes': None,
        'frame_offset_minutes': None,
        'max_idle': 120,
        'next_wakes': [],
        'last_delivery_error': None,
    }


def validate_schedule_input(data):
    """Validate user-submitted schedule settings and return normalized fields."""
    if not isinstance(data, dict):
        raise ValueError('Invalid schedule payload.')
    enabled = data.get('enabled', False)
    if type(enabled) is not bool:
        raise ValueError('enabled must be a boolean.')
    mode = data.get('mode', 'fixed')
    if mode not in ('fixed', 'interval'):
        raise ValueError('Schedule mode must be fixed or interval.')

    raw_times = data.get('times', ['08:00'])
    if isinstance(raw_times, str):
        raw_times = [part.strip() for part in raw_times.split(',') if part.strip()]
    if not isinstance(raw_times, list):
        raise ValueError('times must be a list of HH:MM values.')
    times = []
    for entry in raw_times:
        if not isinstance(entry, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', entry.strip()):
            raise ValueError('Wake times must use 24-hour HH:MM format (e.g. 08:00).')
        normalized = entry.strip()
        if normalized not in times:
            times.append(normalized)
    if enabled and mode == 'fixed' and not times:
        raise ValueError('Choose at least one wake time.')
    if len(times) > MAX_WAKE_TIMES:
        raise ValueError(f'Maximum {MAX_WAKE_TIMES} wake times per frame.')
    times.sort()

    raw_days = data.get('weekdays', list(VALID_WEEKDAYS))
    if not isinstance(raw_days, list):
        raise ValueError('weekdays must be a list.')
    weekdays = [day for day in VALID_WEEKDAYS if day in raw_days]
    if enabled and not weekdays:
        raise ValueError('Select at least one day of the week.')

    interval = data.get('interval_minutes', 1440)
    if type(interval) is not int or interval not in VALID_INTERVAL_MINUTES:
        allowed = ', '.join(str(v) for v in VALID_INTERVAL_MINUTES)
        raise ValueError(f'Interval must be one of {allowed} minutes.')

    return {
        'enabled': enabled,
        'mode': mode,
        'times': times or ['08:00'],
        'weekdays': weekdays or list(VALID_WEEKDAYS),
        'interval_minutes': interval,
    }


def _clean_schedule(raw):
    schedule = default_schedule()
    if not isinstance(raw, dict):
        return schedule
    raw_times = raw.get('times', ['08:00'])
    if isinstance(raw_times, list):
        raw_times = raw_times[:MAX_WAKE_TIMES]
    raw_interval = raw.get('interval_minutes', 1440)
    if type(raw_interval) is not int or raw_interval not in VALID_INTERVAL_MINUTES:
        raw_interval = 1440
    try:
        validated = validate_schedule_input({
            'enabled': raw.get('enabled', False) if type(raw.get('enabled')) is bool else False,
            'mode': raw.get('mode', 'fixed'),
            'times': raw_times,
            'weekdays': raw.get('weekdays', list(VALID_WEEKDAYS)),
            'interval_minutes': raw_interval,
        })
        schedule.update(validated)
    except ValueError:
        pass
    for bool_key in ('pending_sync',):
        if type(raw.get(bool_key)) is bool:
            schedule[bool_key] = raw[bool_key]
    for str_key in ('synced_at', 'sync_error', 'firmware_version'):
        val = raw.get(str_key)
        if isinstance(val, str) and val:
            schedule[str_key] = val
    for int_key in ('server_offset_minutes', 'frame_offset_minutes', 'max_idle'):
        val = raw.get(int_key)
        if type(val) is int:
            schedule[int_key] = val
    if isinstance(raw.get('next_wakes'), list):
        schedule['next_wakes'] = [w for w in raw['next_wakes'] if isinstance(w, str) and w][:10]
    raw_err = raw.get('last_delivery_error')
    if (
        isinstance(raw_err, dict)
        and isinstance(raw_err.get('at'), str) and raw_err['at']
        and isinstance(raw_err.get('message'), str) and raw_err['message']
    ):
        schedule['last_delivery_error'] = {
            'at': raw_err['at'],
            'item_name': str(raw_err.get('item_name') or '')[:120],
            'message': raw_err['message'][:240],
        }
    return schedule


class FrameQueueStore:
    """Thread-safe persistent queue + schedule store for all frames."""

    def __init__(self, root_dir):
        self.root = Path(root_dir)
        self.lock = RLock()
        self._data = {}

    def _frame_dir(self, frame_id):
        return self.root / frame_id

    def _json_path(self, frame_id):
        return self._frame_dir(frame_id) / 'queue.json'

    def _empty(self):
        return {'version': 1, 'items': [], 'schedule': default_schedule()}

    def load_all(self, valid_frame_ids):
        """Load queues for valid_frame_ids, purge orphan directories and missing .bin items."""
        valid = set(valid_frame_ids)
        with self.lock:
            self._data = {}
            if self.root.exists():
                for child in list(self.root.iterdir()):
                    if child.is_dir() and child.name not in valid:
                        shutil.rmtree(child, ignore_errors=True)
            for frame_id in valid:
                self._data[frame_id] = self._load_frame(frame_id)

    def _load_frame(self, frame_id):
        path = self._json_path(frame_id)
        if not path.exists():
            return self._empty()
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return self._empty()
        if not isinstance(raw, dict) or raw.get('version') != 1:
            return self._empty()

        frame_dir = self._frame_dir(frame_id)
        items = []
        changed = False
        for item in raw.get('items', []):
            if not isinstance(item, dict):
                changed = True
                continue
            item_id = item.get('id')
            if not isinstance(item_id, str) or not re.fullmatch(r'[a-f0-9]{8,32}', item_id):
                changed = True
                continue
            bin_file = frame_dir / f'{item_id}.bin'
            if not bin_file.is_file():
                changed = True
                continue
            items.append({
                'id': item_id,
                'name': str(item.get('name') or 'image')[:120],
                'keep': item.get('keep') if type(item.get('keep')) is bool else True,
                'added_at': item.get('added_at') if isinstance(item.get('added_at'), str) else utc_now_iso(),
                'screen': str(item.get('screen') or ''),
                'orientation': str(item.get('orientation') or 'portrait'),
                'bytes': bin_file.stat().st_size,
            })

        state = {
            'version': 1,
            'items': items,
            'schedule': _clean_schedule(raw.get('schedule')),
        }
        if changed:
            self._save_frame(frame_id, state)
        return state

    def _save_frame(self, frame_id, state):
        write_json_atomic(self._json_path(frame_id), state, prefix='.queue-')

    def _ensure(self, frame_id):
        if frame_id not in self._data:
            self._data[frame_id] = self._empty()
        return self._data[frame_id]

    def prune_frames(self, valid_frame_ids):
        """Remove queued data for deleted frames."""
        valid = set(valid_frame_ids)
        with self.lock:
            for frame_id in list(self._data):
                if frame_id not in valid:
                    del self._data[frame_id]
                    shutil.rmtree(self._frame_dir(frame_id), ignore_errors=True)
            if self.root.exists():
                for child in list(self.root.iterdir()):
                    if child.is_dir() and child.name not in valid:
                        shutil.rmtree(child, ignore_errors=True)
            for frame_id in valid:
                self._ensure(frame_id)

    def _serialize_frame(self, frame_id, state):
        return {
            'items': [
                dict(item, preview=f'/queue-media/{frame_id}/{item["id"]}.png')
                for item in state['items']
            ],
            'schedule': dict(state['schedule']),
        }

    def snapshot(self, valid_frame_ids=None):
        with self.lock:
            ids = list(valid_frame_ids) if valid_frame_ids is not None else list(self._data)
            return {fid: self._serialize_frame(fid, self._ensure(fid)) for fid in ids}

    def get_frame(self, frame_id):
        with self.lock:
            return self._serialize_frame(frame_id, self._ensure(frame_id))

    def get_schedule(self, frame_id):
        with self.lock:
            return dict(self._ensure(frame_id)['schedule'])

    def peek_next(self, frame_id):
        """Return (item_dict, bin_path) for items[0], or (None, None) if empty."""
        with self.lock:
            state = self._ensure(frame_id)
            if not state['items']:
                return None, None
            item = dict(state['items'][0])
            return item, self._frame_dir(frame_id) / f'{item["id"]}.bin'

    def item_preview_path(self, frame_id, item_id):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', frame_id) or not re.fullmatch(r'[a-f0-9]{8,32}', item_id):
            return None
        path = self._frame_dir(frame_id) / f'{item_id}.png'
        return path if path.is_file() else None

    def add_item(self, frame_id, bin_source, preview_source, *, name, screen, orientation, keep=True, front=False):
        """Copy an already-converted .bin + preview.png into the frame's queue."""
        bin_source = Path(bin_source)
        preview_source = Path(preview_source)
        with self.lock:
            state = self._ensure(frame_id)
            if len(state['items']) >= MAX_QUEUE_ITEMS:
                raise ValueError(f'Queue is full (maximum {MAX_QUEUE_ITEMS} images per frame).')
            item_id = uuid.uuid4().hex[:16]
            frame_dir = self._frame_dir(frame_id)
            frame_dir.mkdir(parents=True, exist_ok=True)
            target_bin = frame_dir / f'{item_id}.bin'
            target_png = frame_dir / f'{item_id}.png'
            shutil.copyfile(bin_source, target_bin)
            shutil.copyfile(preview_source, target_png)
            item = {
                'id': item_id,
                'name': str(name or 'image')[:120],
                'keep': bool(keep),
                'added_at': utc_now_iso(),
                'screen': screen,
                'orientation': orientation,
                'bytes': target_bin.stat().st_size,
            }
            if front:
                state['items'].insert(0, item)
                position = 1
            else:
                state['items'].append(item)
                position = len(state['items'])
            self._save_frame(frame_id, state)
            return dict(item, preview=f'/queue-media/{frame_id}/{item_id}.png'), position, self._serialize_frame(frame_id, state)

    def remove_item(self, frame_id, item_id):
        with self.lock:
            state = self._ensure(frame_id)
            before = len(state['items'])
            state['items'] = [item for item in state['items'] if item['id'] != item_id]
            if len(state['items']) == before:
                raise KeyError('Queue item not found.')
            frame_dir = self._frame_dir(frame_id)
            (frame_dir / f'{item_id}.bin').unlink(missing_ok=True)
            (frame_dir / f'{item_id}.png').unlink(missing_ok=True)
            self._save_frame(frame_id, state)
            return self._serialize_frame(frame_id, state)

    def move_item(self, frame_id, item_id, direction):
        if direction not in ('up', 'down'):
            raise ValueError('Direction must be up or down.')
        with self.lock:
            state = self._ensure(frame_id)
            items = state['items']
            idx = next((i for i, item in enumerate(items) if item['id'] == item_id), None)
            if idx is None:
                raise KeyError('Queue item not found.')
            target = idx - 1 if direction == 'up' else idx + 1
            if 0 <= target < len(items):
                items[idx], items[target] = items[target], items[idx]
                self._save_frame(frame_id, state)
            return self._serialize_frame(frame_id, state)

    def toggle_keep(self, frame_id, item_id, keep=None):
        with self.lock:
            state = self._ensure(frame_id)
            for item in state['items']:
                if item['id'] == item_id:
                    item['keep'] = (not item['keep']) if keep is None else bool(keep)
                    self._save_frame(frame_id, state)
                    return self._serialize_frame(frame_id, state)
            raise KeyError('Queue item not found.')

    def advance_after_send(self, frame_id, item_id):
        """After successful upload of item_id: rotate Keep item to back, delete Once item."""
        with self.lock:
            state = self._ensure(frame_id)
            items = state['items']
            idx = next((i for i, item in enumerate(items) if item['id'] == item_id), None)
            if idx is None:
                return self._serialize_frame(frame_id, state)
            item = items.pop(idx)
            if item['keep']:
                items.append(item)
            else:
                frame_dir = self._frame_dir(frame_id)
                (frame_dir / f'{item_id}.bin').unlink(missing_ok=True)
                (frame_dir / f'{item_id}.png').unlink(missing_ok=True)
            self._save_frame(frame_id, state)
            return self._serialize_frame(frame_id, state)

    def update_schedule(self, frame_id, updates):
        with self.lock:
            state = self._ensure(frame_id)
            state['schedule'].update(updates)
            self._save_frame(frame_id, state)
            return dict(state['schedule'])

    def mark_dst_drift_if_needed(self, current_server_offset_minutes):
        """On startup, flag fixed-time synced schedules if server UTC offset shifted while stopped."""
        with self.lock:
            for frame_id, state in self._data.items():
                sched = state['schedule']
                if (
                    sched['enabled']
                    and sched['mode'] == 'fixed'
                    and sched['synced_at'] is not None
                    and sched['server_offset_minutes'] is not None
                    and sched['server_offset_minutes'] != current_server_offset_minutes
                ):
                    sched['pending_sync'] = True
                    self._save_frame(frame_id, state)
