#!/usr/bin/env python3
"""Single-page local Fraimic editor. No web framework or JavaScript build required."""
import argparse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html import escape
import ipaddress
import json
import math
import os
from multiprocessing import get_context
from pathlib import Path
import re
import secrets
import signal
import tempfile
from threading import RLock
import unicodedata
import urllib.error
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import webbrowser

from branding import DEFAULT_APP_NAME, load_app_name
from image_background import extend_to_frame, flatten, gradient_colors, has_transparency, background_color
from PIL import Image, ImageOps
import convert_to_bin_spectra6 as converter
from decode_bin import decode
from frame_api import battery_message, read_battery, upload_bin, upload_error
from frame_queue import FrameQueueStore, validate_schedule_input, write_json_atomic
from panels import panel_options
from scheduler import (
    WakeScheduler,
    send_next_queued_image,
    server_utc_offset_minutes,
    sync_frame_schedule,
)

ROOT = Path(__file__).resolve().parent
MAX_UPLOAD = 60 * 1024 * 1024
MAX_PIXELS = 40_000_000


def load_api_token(environ=None):
    """Optional static Bearer token for local scripts/automation (empty = disabled)."""
    env = os.environ if environ is None else environ
    raw = env.get('STILLROOM_API_TOKEN', '')
    token = raw.strip()
    if not token:
        return None
    if any(c.isspace() or not c.isprintable() for c in token):
        raise ValueError('STILLROOM_API_TOKEN must not contain whitespace or control characters')
    return token


def parse_bool_param(value, default):
    if value is None:
        return default
    lowered = str(value).strip().lower()
    if lowered in ('1', 'true', 'yes', 'on'):
        return True
    if lowered in ('0', 'false', 'no', 'off'):
        return False
    raise APIError(f'Invalid boolean parameter: {value}')


def validate_origin(value):
    """An exact browser origin, including any externally published port."""
    parsed = urlsplit(value)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment
            or any(c.isspace() for c in value)):
        raise ValueError('Public origin must be http(s)://hostname[:port], without a path or trailing slash')
    # Accessing port validates its syntax/range.
    if parsed.port == 0:
        raise ValueError('Public origin port must be between 1 and 65535')
    return value


class APIError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def validate_host(host):
    if not isinstance(host, str) or not host or len(host) > 253:
        raise APIError('Enter a hostname or IP address.')
    if any(c in host for c in '/\\@?# \t\r\n'):
        raise APIError('Use a hostname or IP, without http:// or a path.')
    try:
        parsed = urlsplit('http://' + host)
        hostname, port = parsed.hostname, parsed.port
        if not hostname or port == 0 or host.endswith(':'):
            raise ValueError()
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            if not re.fullmatch(r'(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?', hostname):
                raise ValueError()
    except ValueError:
        raise APIError('Invalid hostname, IP address or port.')
    return host


def slugify_frame_id(name, existing_ids):
    """Derive a clean, unique URL-friendly API ID from a frame's friendly name."""
    normalized = unicodedata.normalize('NFKD', str(name or '')).encode('ascii', 'ignore').decode('ascii')
    base = re.sub(r'[^a-z0-9]+', '-', normalized.lower()).strip('-')[:60]
    if not base:
        base = uuid.uuid4().hex[:12]
    candidate = base
    suffix = 2
    while candidate in existing_ids:
        tail = f'-{suffix}'
        candidate = base[:80 - len(tail)] + tail
        suffix += 1
    return candidate


def validate_frames(data):
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('frames'), list):
        raise APIError('Configuration must contain version: 1 and a frames array.')
    if len(data['frames']) > 100:
        raise APIError('Too many frames (maximum 100).')
    result, ids = [], set()
    # Reserve explicit IDs first so newly generated slugs never collide with them.
    reserved = {
        item.get('id')
        for item in data['frames']
        if isinstance(item, dict) and isinstance(item.get('id'), str) and item.get('id')
    }
    for item in data['frames']:
        if not isinstance(item, dict):
            raise APIError('Invalid frame configuration.')
        name = item.get('name', '')
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise APIError('Give each frame a name (1–100 characters).')
        key = item.get('id') or slugify_frame_id(name, ids | reserved)
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', key) or key in ids:
            raise APIError('Frame IDs must be unique letters, numbers, underscores or hyphens.')
        if item.get('screen') not in converter.PANELS or item.get('orientation') not in ('portrait', 'landscape'):
            raise APIError('Choose a panel model and orientation for each frame.')
        result.append(dict(id=key, name=name.strip(), host=validate_host(item.get('host')),
                           screen=item['screen'], orientation=item['orientation']))
        ids.add(key)
    return {'version': 1, 'frames': result}


def validate_settings(data):
    if not isinstance(data, dict):
        raise APIError('Invalid image settings.')
    out = {}
    for key, choices, default in [('background', ('solid', 'gradient'), 'solid'),
                                  ('fit', ('crop', 'letterbox'), 'crop'),
                                  ('letterbox', ('black', 'white'), 'black'),
                                  ('profile', tuple(converter.PROFILES), converter.DEFAULT_PROFILE),
                                  ('dither', tuple(converter.DITHERS), converter.DEFAULT_DITHER)]:
        out[key] = data.get(key, default)
        if out[key] not in choices:
            raise APIError(f'Invalid {key}.')
    try:
        out['background_color'] = background_color(data.get('background_color', '#000000' if data.get('letterbox') == 'black' else '#ffffff'))
    except ValueError as exc:
        raise APIError(str(exc))
    out['rotation'] = data.get('rotation', 0)
    if type(out['rotation']) is not int or out['rotation'] not in (0, 90, 180, 270):
        raise APIError('Rotation must be 0, 90, 180 or 270.')
    for key, default, low, high in [('background_angle', 90, 0, 360), ('zoom', 1, 1, 4), ('x', .5, 0, 1), ('y', .5, 0, 1),
                                  ('brightness', converter.PROFILES[out['profile']]['brightness'], 0, 2),
                                  ('contrast', converter.PROFILES[out['profile']]['contrast'], 0, 2),
                                  ('saturation', converter.PROFILES[out['profile']]['saturation'], 0, 2)]:
        value = data.get(key, default)
        if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
            raise APIError(f'Invalid {key} (expected {low}–{high}).')
        out[key] = value
    return out


def compose_image(image, frame, settings):
    """Fit in display coordinates; the browser uses exactly the same crop formula."""
    panel = converter.PANELS[frame['screen']]
    orientation = frame['orientation']
    colors = gradient_colors(image)
    image = image.rotate(-settings['rotation'], expand=True)
    width, height = (panel.width, panel.height) if orientation == 'portrait' else (panel.height, panel.width)
    if settings['fit'] == 'crop':
        crop_w = min(image.width, image.height * width / height) / settings['zoom']
        crop_h = crop_w * height / width
        left = (image.width - crop_w) * settings['x']
        top = (image.height - crop_h) * settings['y']
        picture = image.resize((width, height), Image.Resampling.LANCZOS,
                               box=(left, top, min(image.width, left + crop_w), min(image.height, top + crop_h)))
    else:
        picture = converter.scale_to_frame(image, 'letterbox', panel, orientation)
    picture = converter.enhance_subject(picture, settings['brightness'], settings['contrast'], settings['saturation'], settings['profile'])
    picture = extend_to_frame(picture, (width, height), settings['fit'] == 'letterbox')
    picture = flatten(picture, settings.get('background', 'solid'), settings.get('background_color', '#ffffff'), settings.get('background_angle', 90), colors)
    return picture


def convert_job(source_path, directory, frame, settings):
    """Spawn-safe worker, shared palette/packing with the CLI; returns real BIN preview."""
    with Image.open(source_path) as source:
        image = compose_image(source.convert('RGBA'), frame, settings)
    if frame['orientation'] == 'landscape':
        image = image.transpose(Image.Transpose.ROTATE_270)
    indices = converter.quantize_image(image, settings['dither'])
    target = Path(directory) / 'image.bin'
    converter.generate_binary_file(indices, target, converter.PANELS[frame['screen']])
    preview, _ = decode(target)
    if frame['orientation'] == 'landscape':
        preview = preview.transpose(Image.Transpose.ROTATE_90)
    preview.save(Path(directory) / 'preview.png')
    return target.stat().st_size


def load_frame_status(path):
    """Load persisted runtime frame status; fall back cleanly if missing or corrupted."""
    empty = {'version': 1, 'frames': {}}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('frames'), dict):
        return empty
    cleaned = {}
    for frame_id, entry in data['frames'].items():
        if not isinstance(frame_id, str) or not isinstance(entry, dict):
            continue
        battery = entry.get('battery')
        checked_at = entry.get('checked_at')
        if not isinstance(battery, dict) or not isinstance(checked_at, str) or not checked_at:
            continue
        percent = battery.get('percent')
        if type(percent) not in (int, float) or not 0 <= percent <= 100 or not math.isfinite(percent):
            continue
        charging = battery.get('charging')
        cleaned[frame_id] = {
            'battery': {'percent': percent, 'charging': charging if type(charging) is bool else None},
            'checked_at': checked_at,
        }
    return {'version': 1, 'frames': cleaned}


def save_queue_thumbnail(source_png, target_png, max_size=240):
    """Save a smooth LANCZOS thumbnail so dithered previews do not alias in the queue UI."""
    with Image.open(source_png) as image:
        thumb = image.convert('RGB')
        thumb.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        thumb.save(target_png, format='PNG', optimize=True)


class Studio:
    def __init__(self, config_path, app_name=DEFAULT_APP_NAME, api_token=None):
        self.app_name = app_name
        self.api_token = api_token
        self.config_path = Path(config_path)
        self.status_path = self.config_path.with_name('frame_status.json')
        self.config = validate_frames(json.loads(self.config_path.read_text())) if self.config_path.exists() else {'version': 1, 'frames': []}
        self.frame_status = load_frame_status(self.status_path)
        valid_ids = {item['id'] for item in self.config['frames']}
        pruned_status = {k: v for k, v in self.frame_status['frames'].items() if k in valid_ids}
        if pruned_status != self.frame_status['frames']:
            self.frame_status = {'version': 1, 'frames': pruned_status}
            if self.status_path.exists():
                write_json_atomic(self.status_path, self.frame_status, prefix='.frame-status-')
        self.queue_store = FrameQueueStore(self.config_path.with_name('queue'))
        self.queue_store.load_all(valid_ids)
        self.queue_store.mark_dst_drift_if_needed(server_utc_offset_minutes())
        self.temp = tempfile.TemporaryDirectory(prefix='fraimic-studio-')
        self.root = Path(self.temp.name)
        self.token = secrets.token_urlsafe(32)
        self.lock = RLock()
        self.sources, self.jobs = {}, {}
        self.processes = ProcessPoolExecutor(max_workers=1, mp_context=get_context('spawn'))
        self.transfers = ThreadPoolExecutor(max_workers=1)
        self.scheduler = WakeScheduler(self.list_frames, self.queue_store, on_battery=self.record_battery)
        self.scheduler.start()

    def list_frames(self):
        with self.lock:
            return [dict(item) for item in self.config['frames']]

    def close(self):
        self.scheduler.stop()
        self.processes.shutdown(wait=True)
        self.transfers.shutdown(wait=True)
        self.temp.cleanup()

    def save_config(self, data):
        config = validate_frames(data)
        with self.lock:
            write_json_atomic(self.config_path, config, prefix='.frames-')
            self.config = config
            valid_ids = {item['id'] for item in config['frames']}
            pruned = {k: v for k, v in self.frame_status['frames'].items() if k in valid_ids}
            if pruned != self.frame_status['frames']:
                self.frame_status = {'version': 1, 'frames': pruned}
                if self.status_path.exists() or pruned:
                    write_json_atomic(self.status_path, self.frame_status, prefix='.frame-status-')
            self.queue_store.prune_frames(valid_ids)
        self.scheduler.notify()
        return config

    def record_battery(self, frame_id, battery):
        """Persist a valid battery reading; never erase the last known value on failure."""
        with self.lock:
            if battery is None:
                existing = self.frame_status['frames'].get(frame_id)
                return dict(existing) if existing else None
            entry = {
                'battery': {
                    'percent': battery['percent'],
                    'charging': battery['charging'],
                },
                'checked_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z'),
            }
            self.frame_status['frames'][frame_id] = entry
            write_json_atomic(self.status_path, self.frame_status, prefix='.frame-status-')
            return dict(entry)

    def refresh_battery(self, frame_id):
        """On-demand GET /api/info for one saved frame; never polls in the background."""
        frame = self.frame(frame_id)
        battery = read_battery(frame['host'])
        if battery is not None:
            entry = self.record_battery(frame['id'], battery)
            return {
                'ok': True,
                'frame_id': frame['id'],
                'status': entry,
                'message': f'Battery updated from {frame["name"]}: {battery["percent"]:g}%'
                           f'{" · charging" if battery["charging"] is True else ""}.',
            }
        with self.lock:
            cached = self.frame_status['frames'].get(frame['id'])
            cached = dict(cached) if cached else None
        return {
            'ok': False,
            'frame_id': frame['id'],
            'status': cached,
            'message': f'{frame["name"]} appears asleep — tap the frame to wake it, then try again.',
        }

    def add_job_to_queue(self, frame_id, data):
        with self.lock:
            frame = self.frame(frame_id)
            job = self.jobs.get(data.get('job_id'))
            if not job or job['status'] not in ('ready', 'sent', 'upload_error'):
                raise APIError('Convert the image before adding it to the queue.', 409)
            if job['frame']['screen'] != frame['screen'] or job['frame']['orientation'] != frame['orientation']:
                raise APIError('The frame configuration changed. Convert again before queueing.', 409)
            source = self.sources.get(job['source_id']) or {}
            name = source.get('name') or 'image'
            bin_path = self.root / job['id'] / 'image.bin'
            preview_path = self.root / job['id'] / 'preview.png'
            keep = data.get('keep', True)
            front = data.get('front', False)
            if type(keep) is not bool or type(front) is not bool:
                raise APIError('keep and front must be booleans.')
        try:
            with tempfile.TemporaryDirectory(prefix='fraimic-thumb-') as tmp:
                thumb_path = Path(tmp) / 'thumb.png'
                save_queue_thumbnail(preview_path, thumb_path)
                item, position, queue = self.queue_store.add_item(
                    frame['id'],
                    bin_path,
                    thumb_path,
                    name=name,
                    screen=frame['screen'],
                    orientation=frame['orientation'],
                    keep=keep,
                    front=front,
                )
        except ValueError as exc:
            raise APIError(str(exc))
        self.scheduler.notify()
        return {'item': item, 'position': position, 'queue': queue}

    def add_raw_to_queue(self, frame_id, raw, filename, query):
        """Accept a raw image (PNG/JPG/WebP/HEIC) or .bin directly into a frame's queue."""
        frame = self.frame(frame_id)
        panel = converter.PANELS[frame['screen']]
        keep = parse_bool_param(query.get('keep', [None])[0], True)
        front = parse_bool_param(query.get('front', [None])[0], False)
        clean_name = Path(filename).name if filename else ''
        suffix = Path(clean_name).suffix.lower() if clean_name else ''

        def try_open_image():
            import io
            with Image.open(io.BytesIO(raw)) as source:
                if source.width * source.height > MAX_PIXELS:
                    raise APIError('Image too large (maximum 40 megapixels).')
                transposed = ImageOps.exif_transpose(source)
                return transposed.convert('RGBA')

        is_bin = suffix == '.bin'
        image = None
        if not is_bin:
            if suffix and suffix not in ('.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif'):
                raise APIError('Choose a JPG, PNG, WebP, HEIC image or .bin file.')
            if suffix in ('.heic', '.heif') and not converter.HEIC_SUPPORTED:
                raise APIError('HEIC support requires pillow-heif. Install it in your Python environment.')
            try:
                image = try_open_image()
            except APIError:
                raise
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                if not suffix and len(raw) == panel.bin_size:
                    is_bin = True
                else:
                    raise APIError(f'Unable to read this image: {exc}')

        with tempfile.TemporaryDirectory(prefix='fraimic-api-queue-') as tmp:
            tmpdir = Path(tmp)
            target_bin = tmpdir / 'image.bin'
            target_png = tmpdir / 'preview.png'
            if is_bin:
                if len(raw) != panel.bin_size:
                    raise APIError(
                        f'BIN must be exactly {panel.bin_size} bytes for panel {frame["screen"]}, got {len(raw)}.'
                    )
                target_bin.write_bytes(raw)
                try:
                    preview, _ = decode(target_bin)
                except ValueError as exc:
                    raise APIError(f'Invalid BIN file: {exc}')
                if frame['orientation'] == 'landscape':
                    preview = preview.transpose(Image.Transpose.ROTATE_90)
                preview.save(target_png)
                display_name = clean_name or 'image.bin'
            else:
                raw_settings = {}
                for key in ('fit', 'profile', 'dither', 'background', 'background_color', 'letterbox'):
                    if key in query and query[key]:
                        raw_settings[key] = query[key][0]
                if 'rotation' in query and query['rotation']:
                    try:
                        raw_settings['rotation'] = int(query['rotation'][0])
                    except ValueError:
                        raise APIError('Rotation must be 0, 90, 180 or 270.')
                if 'background_angle' in query and query['background_angle']:
                    try:
                        raw_settings['background_angle'] = float(query['background_angle'][0])
                    except ValueError:
                        raise APIError('Invalid background_angle.')
                settings = validate_settings(raw_settings)
                source_path = tmpdir / 'source.png'
                image.save(source_path)
                try:
                    convert_job(str(source_path), str(tmpdir), frame, settings)
                except ValueError as exc:
                    raise APIError(str(exc))
                display_name = clean_name or 'image.png'

            thumb_png = tmpdir / 'thumb.png'
            save_queue_thumbnail(target_png, thumb_png)
            try:
                item, position, queue = self.queue_store.add_item(
                    frame['id'],
                    target_bin,
                    thumb_png,
                    name=display_name,
                    screen=frame['screen'],
                    orientation=frame['orientation'],
                    keep=keep,
                    front=front,
                )
            except ValueError as exc:
                raise APIError(str(exc))
        self.scheduler.notify()
        return {'item': item, 'position': position, 'queue': queue}

    def queue_action(self, frame_id, action, data):
        frame = self.frame(frame_id)
        if action == 'send-next':
            result = send_next_queued_image(frame, self.queue_store, on_battery=self.record_battery)
            self.scheduler.notify()
            result['frame_id'] = frame['id']
            result.setdefault('queue', self.queue_store.get_frame(frame['id']))
            return result
        if action == 'dismiss-error':
            self.queue_store.update_schedule(frame['id'], {'last_delivery_error': None})
            return {'frame_id': frame['id'], 'queue': self.queue_store.get_frame(frame['id'])}
        item_id = data.get('item_id')
        if not isinstance(item_id, str) or not item_id:
            raise APIError('Missing item_id.')
        try:
            if action == 'remove':
                queue = self.queue_store.remove_item(frame['id'], item_id)
            elif action == 'move':
                queue = self.queue_store.move_item(frame['id'], item_id, data.get('direction'))
            elif action == 'toggle':
                keep = data.get('keep')
                if keep is not None and type(keep) is not bool:
                    raise APIError('keep must be a boolean.')
                queue = self.queue_store.toggle_keep(frame['id'], item_id, keep=keep)
            else:
                raise APIError('Unknown queue action.', 404)
        except KeyError as exc:
            raise APIError(str(exc), 404)
        except ValueError as exc:
            raise APIError(str(exc))
        self.scheduler.notify()
        return {'frame_id': frame['id'], 'queue': queue}

    def save_schedule(self, frame_id, data):
        frame = self.frame(frame_id)
        try:
            validated = validate_schedule_input(data)
        except ValueError as exc:
            raise APIError(str(exc))
        self.queue_store.update_schedule(frame['id'], dict(validated, sync_error=None))
        result = sync_frame_schedule(frame, self.queue_store, on_battery=self.record_battery)
        self.scheduler.notify()
        result['frame_id'] = frame['id']
        result['queue'] = self.queue_store.get_frame(frame['id'])
        return result

    def sync_schedule(self, frame_id):
        frame = self.frame(frame_id)
        result = sync_frame_schedule(frame, self.queue_store, on_battery=self.record_battery)
        self.scheduler.notify()
        result['frame_id'] = frame['id']
        result['queue'] = self.queue_store.get_frame(frame['id'])
        return result

    def frame(self, key):
        for frame in self.config['frames']:
            if frame['id'] == key:
                return dict(frame)
        raise APIError('Select a saved frame first.')

    def add_image(self, raw, name):
        suffix = Path(name).suffix.lower()
        if suffix not in ('.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif'):
            raise APIError('Choose a JPG, PNG, WebP or HEIC image.')
        if suffix in ('.heic', '.heif') and not converter.HEIC_SUPPORTED:
            raise APIError('HEIC support requires pillow-heif. Install it in your Python environment.')
        import io
        try:
            with Image.open(io.BytesIO(raw)) as source:
                if source.width * source.height > MAX_PIXELS:
                    raise APIError('Image too large (maximum 40 megapixels).')
                source = ImageOps.exif_transpose(source)
                image = source.convert('RGBA')
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise APIError(f'Unable to read this image: {exc}')
        key = uuid.uuid4().hex
        directory = self.root / key
        directory.mkdir()
        image.save(directory / 'source.png')
        transparent = has_transparency(image)
        colors = gradient_colors(image)
        width, height = image.size
        image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
        image.save(directory / 'source-preview.png')
        info = dict(transparent=transparent, background_colors=colors, id=key, name=Path(name).name, width=width, height=height,
                    url=f'/media/{key}/source-preview.png')
        with self.lock:
            self.sources[key] = info
        return info

    def start_conversion(self, data):
        with self.lock:
            if any(j['status'] == 'converting' for j in self.jobs.values()):
                raise APIError('A conversion is already running. Please wait.', 409)
            frame = self.frame(data.get('frame_id'))
            source_id = data.get('source_id')
            if source_id not in self.sources:
                raise APIError('Choose an image first.')
            settings = validate_settings(data.get('settings'))
            key = uuid.uuid4().hex
            directory = self.root / key
            directory.mkdir()
            job = dict(id=key, status='converting', frame=frame, settings=settings,
                       source_id=source_id, message='Converting image…')
            self.jobs[key] = job
            future = self.processes.submit(convert_job, str(self.root / source_id / 'source.png'), str(directory), frame, settings)
            future.add_done_callback(lambda done: self.converted(key, done))
            return dict(job)

    def converted(self, key, future):
        with self.lock:
            try:
                size = future.result()
                self.jobs[key].update(status='ready', bytes=size, preview=f'/media/{key}/preview.png',
                                      bin=f'/media/{key}/image.bin', message='Conversion ready. Check the preview before sending.')
            except Exception as exc:
                self.jobs[key].update(status='error', message=f'Conversion failed: {exc}')

    def start_upload(self, data):
        with self.lock:
            job = self.jobs.get(data.get('job_id'))
            if not job or job['status'] not in ('ready', 'sent', 'upload_error'):
                raise APIError('Convert the image before sending it.', 409)
            if self.frame(data.get('frame_id')) != job['frame']:
                raise APIError('The frame configuration changed. Convert again before sending.', 409)
            if any(j['status'] == 'sending' for j in self.jobs.values()):
                raise APIError('An upload is already running.', 409)
            job.update(status='sending', message='Sending to the frame…', battery=None)
            self.transfers.submit(self.transfer, job['id'])
            return dict(job)

    def transfer(self, key):
        frame = self.jobs[key]['frame']
        battery = None
        frame_status = None
        try:
            status, body = upload_bin(frame['host'], self.root / key / 'image.bin', screen=frame['screen'])
            if not 200 <= status < 300:
                raise ValueError(f'HTTP {status}: {body}')
            rejection = upload_error(body)
            if rejection is not None:
                raise ValueError(rejection)
            message = f'Image accepted by {frame["name"]} (HTTP {status}). The frame may still be rendering.'
            battery = read_battery(frame['host'])
            frame_status = self.record_battery(frame['id'], battery)
            sched = self.queue_store.get_schedule(frame['id'])
            if sched.get('pending_sync') and sched.get('sync_error') != 'firmware_too_old':
                sync_frame_schedule(frame, self.queue_store, on_battery=self.record_battery)
                self.scheduler.notify()
            message += ' ' + battery_message(battery)
            state = 'sent'
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(4096).decode('utf-8', 'replace')
            state, message = 'upload_error', f'Frame rejected the image: HTTP {exc.code}. {detail}'
        except Exception as exc:
            state, message = 'upload_error', f'Upload failed. Check that the frame is awake and on this network. {exc}'
        with self.lock:
            self.jobs[key].update(
                status=state,
                message=message,
                battery=battery,
                frame_status=frame_status,
                queue=self.queue_store.get_frame(frame['id']),
            )


class Handler(BaseHTTPRequestHandler):
    server_version = 'FraimicLocal/1.0'

    @property
    def studio(self):
        return self.server.studio

    def log_message(self, format, *args):
        pass

    def reply(self, data, status=200, content_type='application/json'):
        if content_type == 'application/json':
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def check_request(self, write=False):
        expected = f'127.0.0.1:{self.server.server_port}'
        allowed = {expected: 'http://' + expected}
        public_origin = getattr(self.server, 'public_origin', None)
        if public_origin:
            allowed[urlsplit(public_origin).netloc] = public_origin
        host = self.headers.get('Host')
        if host not in allowed:
            raise APIError('Invalid host.', 403)
        origin = self.headers.get('Origin')
        if origin and origin != allowed[host]:
            raise APIError('Cross-origin request rejected.', 403)
        if write:
            studio_ok = secrets.compare_digest(self.headers.get('X-Studio-Token', ''), self.studio.token)
            auth = self.headers.get('Authorization', '')
            bearer_ok = (
                bool(self.studio.api_token)
                and not origin
                and auth.startswith('Bearer ')
                and secrets.compare_digest(auth[7:], self.studio.api_token)
            )
            if not (studio_ok or bearer_ok):
                if auth.startswith('Bearer '):
                    raise APIError('Invalid API token.', 403)
                raise APIError('Session expired. Reload the page.', 403)

    def do_GET(self):
        try:
            self.check_request()
            path = urlsplit(self.path).path
            if path == '/api/state':
                with self.studio.lock:
                    frame_ids = [item['id'] for item in self.studio.config['frames']]
                    return self.reply(dict(
                        config=self.studio.config,
                        frame_status=self.studio.frame_status['frames'],
                        queues=self.studio.queue_store.snapshot(frame_ids),
                        server_offset_minutes=server_utc_offset_minutes(),
                        token=self.studio.token,
                        panels=panel_options(),
                        dithers=converter.dither_options(),
                        default_dither=converter.DEFAULT_DITHER,
                        heic=converter.HEIC_SUPPORTED,
                        profiles=converter.PROFILES,
                        default_profile=converter.DEFAULT_PROFILE,
                        config_path=str(self.studio.config_path),
                    ))
            if path.startswith('/api/jobs/'):
                with self.studio.lock:
                    job = self.studio.jobs.get(path.rsplit('/', 1)[-1])
                    if job is None:
                        raise APIError('Unknown conversion.', 404)
                    return self.reply(job)
            static = {'/': ('index.html', 'text/html; charset=utf-8'),
                      '/style.css': ('style.css', 'text/css; charset=utf-8'),
                      '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                      '/icon.png': ('icon.png', 'image/png'),
                      '/favicon.ico': ('favicon.ico', 'image/x-icon'),
                      '/apple-touch-icon.png': ('apple-touch-icon.png', 'image/png'),
                      '/icon.svg': ('icon.svg', 'image/svg+xml')}
            if path in static:
                filename, mime = static[path]
                content = (ROOT / 'web' / filename).read_bytes()
                if filename == 'index.html':
                    content = content.decode('utf-8').replace('{{APP_NAME}}', escape(self.studio.app_name)).encode('utf-8')
                return self.reply(content, content_type=mime)
            match = re.fullmatch(r'/media/([a-f0-9]{32})/(source-preview\.png|preview\.png|image\.bin)', path)
            if match:
                file = self.studio.root / match[1] / match[2]
                if file.is_file():
                    mime = 'image/png' if file.suffix == '.png' else 'application/octet-stream'
                    return self.reply(file.read_bytes(), content_type=mime)
            qmatch = re.fullmatch(r'/queue-media/([A-Za-z0-9_-]{1,80})/([a-f0-9]{8,32})\.png', path)
            if qmatch:
                file = self.studio.queue_store.item_preview_path(qmatch[1], qmatch[2])
                if file is not None:
                    return self.reply(file.read_bytes(), content_type='image/png')
            raise APIError('Not found.', 404)
        except APIError as exc:
            self.reply({'error': str(exc)}, exc.status)
        except OSError as exc:
            self.reply({'error': str(exc)}, 500)

    def do_POST(self):
        try:
            self.check_request(write=True)
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            content_type = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            queue_match = re.fullmatch(r'/api/frames/([A-Za-z0-9_-]{1,80})/queue', path)
            has_filename = bool(self.headers.get('X-Filename'))
            could_be_raw_queue = bool(queue_match) and content_type != 'application/json'
            limit = MAX_UPLOAD if (path == '/api/images' or could_be_raw_queue) else 65536
            try:
                size = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise APIError('Invalid request size.')
            if not 0 < size <= limit:
                raise APIError('File or request too large (image limit: 60 MB).', 413)
            raw = self.rfile.read(size)
            raw_queue_upload = (
                could_be_raw_queue
                and (has_filename or not raw.lstrip().startswith(b'{'))
            )
            if path == '/api/images':
                result = self.studio.add_image(raw, unquote(self.headers.get('X-Filename', 'image')))
            elif raw_queue_upload:
                result = self.studio.add_raw_to_queue(
                    queue_match[1],
                    raw,
                    unquote(self.headers.get('X-Filename', '')),
                    query,
                )
            else:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise APIError('Expected a JSON object.')
                if path == '/api/config':
                    result = self.studio.save_config(data)
                elif path == '/api/convert':
                    result = self.studio.start_conversion(data)
                elif path == '/api/send':
                    result = self.studio.start_upload(data)
                else:
                    frame_match = re.fullmatch(
                        r'/api/frames/([A-Za-z0-9_-]{1,80})/(battery|queue|queue/(?:remove|move|toggle|send-next|dismiss-error)|schedule|schedule/sync)',
                        path,
                    )
                    if not frame_match:
                        raise APIError('Not found.', 404)
                    fid, route = frame_match[1], frame_match[2]
                    if route == 'battery':
                        result = self.studio.refresh_battery(fid)
                    elif route == 'queue':
                        result = self.studio.add_job_to_queue(fid, data)
                    elif route.startswith('queue/'):
                        result = self.studio.queue_action(fid, route.split('/', 1)[1], data)
                    elif route == 'schedule':
                        result = self.studio.save_schedule(fid, data)
                    elif route == 'schedule/sync':
                        result = self.studio.sync_schedule(fid)
            self.reply(result)
        except APIError as exc:
            self.reply({'error': str(exc)}, exc.status)
        except (ValueError, TypeError, OSError) as exc:
            self.reply({'error': str(exc)}, 400)


def main():
    parser = argparse.ArgumentParser(description='Open the local, single-page Fraimic editor.')
    parser.add_argument('-c', '--config', type=Path, default=ROOT / 'frames.json', help='Frame JSON file (default: frames.json beside this script)')
    parser.add_argument('-p', '--port', type=int, default=0, help='Local port (default: choose a free port)')
    parser.add_argument('-n', '--no-browser', action='store_true', help='Print the URL without opening a browser')
    parser.add_argument('-b', '--bind', default='127.0.0.1', help='Listen address (default: 127.0.0.1; use 0.0.0.0 for Docker/LAN)')
    parser.add_argument('-u', '--public-origin', default=os.environ.get('FRAIMIC_PUBLIC_ORIGIN'), help='Exact browser origin for LAN access, e.g. http://tower:8080 (or FRAIMIC_PUBLIC_ORIGIN)')
    args = parser.parse_args()
    if args.bind != '127.0.0.1' and not args.public_origin:
        parser.error('--public-origin is required when listening outside 127.0.0.1')
    if args.public_origin:
        try:
            validate_origin(args.public_origin)
        except ValueError as exc:
            parser.error(str(exc))
    def stop(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    studio = None
    try:
        studio = Studio(args.config.resolve(), app_name=load_app_name(), api_token=load_api_token())
        with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
            server.studio = studio
            server.public_origin = args.public_origin
            url = args.public_origin or f'http://127.0.0.1:{server.server_port}'
            print(f'{studio.app_name}: {url}\nFrames: {studio.config_path}\nTemporary files: {studio.root}\nPress Ctrl+C to stop and remove temporary images.', flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            server.serve_forever()
    except KeyboardInterrupt:
        print(f'\nClosing {studio.app_name if studio else DEFAULT_APP_NAME}…')
    except (OSError, ValueError, APIError) as exc:
        parser.exit(1, f'Error: {exc}\n')
    finally:
        if studio:
            studio.close()


if __name__ == '__main__':
    main()
