"""Wake-schedule synchronization, timezone/DST handling, and background delivery.

Design goals:
- No external dependencies (Python stdlib only).
- All absolute timestamps are stored and compared in UTC.
- Human recurring wake times (e.g. '08:00') are stored in user local time and
  translated to each frame's own clock offset (detected automatically from
  /api/info and /api/wake-schedule).
- Zero polling outside scheduled wake windows; one lightweight coordinator
  thread delegates actual network I/O to a small worker pool.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sys
from threading import Event, Lock, Thread
import time

from frame_api import (
    FrameAPIError,
    VALID_WEEKDAYS,
    read_info,
    read_wake_schedule,
    set_wake_schedule,
    sleep_frame,
    upload_bin,
    upload_error,
)
from frame_queue import utc_now_iso

UPLOAD_RETRY_SECONDS = 20.0
UPLOAD_MAX_ATTEMPTS = 4
WAKE_POLL_SECONDS = 10.0
TIME_SYNC_RETRY_SECONDS = 3.0
MIN_RETRY_REMAINING_BY_SCREEN = {'315': 40.0, '133': 15.0}
DEFAULT_MIN_RETRY_REMAINING = 20.0


def _log(message):
    stamp = datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')
    print(f'[{stamp}] [scheduler] {message}', file=sys.stderr, flush=True)


def server_utc_offset_minutes(now=None):
    """Return the local machine/container UTC offset in minutes (e.g. +60 CET, +120 CEST)."""
    current = datetime.now().astimezone() if now is None else now
    offset = current.utcoffset()
    return int(round(offset.total_seconds() / 60)) if offset is not None else 0


def parse_utc_iso(value):
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def parse_frame_offset_from_info(local_time_str, now_utc=None):
    """Estimate frame UTC offset (minutes, rounded to 15 min) from device.local_time."""
    if not isinstance(local_time_str, str) or not local_time_str:
        return None
    try:
        frame_local = datetime.fromisoformat(local_time_str)
    except ValueError:
        return None
    if frame_local.tzinfo is not None:
        offset = frame_local.utcoffset()
        return int(round(offset.total_seconds() / 60)) if offset is not None else None
    ref = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
    frame_as_utc = frame_local.replace(tzinfo=timezone.utc)
    diff_minutes = (frame_as_utc - ref).total_seconds() / 60.0
    rounded = int(round(diff_minutes / 15.0) * 15)
    if not -720 <= rounded <= 840:
        return None
    return rounded


def parse_next_wakes(raw_wakes):
    """Convert frame next_wakes ISO strings into (utc_iso_list, exact_frame_offset_minutes)."""
    utc_wakes = []
    detected_offset = None
    if not isinstance(raw_wakes, list):
        return utc_wakes, detected_offset
    for entry in raw_wakes:
        if not isinstance(entry, str) or not entry:
            continue
        try:
            dt = datetime.fromisoformat(entry.replace('Z', '+00:00'))
        except ValueError:
            continue
        if dt.tzinfo is None:
            continue
        if detected_offset is None and dt.utcoffset() is not None:
            detected_offset = int(round(dt.utcoffset().total_seconds() / 60))
        utc_wakes.append(dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z'))
    return utc_wakes, detected_offset


def translate_fixed_schedule(times, weekdays, server_offset_minutes, frame_offset_minutes):
    """Translate user local HH:MM times & weekdays into the frame's clock offset."""
    delta = frame_offset_minutes - server_offset_minutes
    translated_times = []
    day_shifts = set()
    for entry in times:
        hour, minute = (int(part) for part in entry.split(':'))
        total = hour * 60 + minute + delta
        day_shift, mod = divmod(total, 1440)
        hh, mm = divmod(mod, 60)
        label = f'{hh:02d}:{mm:02d}'
        if label not in translated_times:
            translated_times.append(label)
        day_shifts.add(day_shift)

    shifted_days = []
    for day in weekdays:
        idx = VALID_WEEKDAYS.index(day)
        for shift in day_shifts:
            mapped = VALID_WEEKDAYS[(idx + shift) % 7]
            if mapped not in shifted_days:
                shifted_days.append(mapped)
    ordered_days = [d for d in VALID_WEEKDAYS if d in shifted_days]
    return translated_times, ordered_days


def extrapolate_next_wake_utc(schedule, now_utc=None):
    """Find the next upcoming UTC wake instant from saved next_wakes, or extrapolate if stale."""
    now = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
    max_idle = max(30, int(schedule.get('max_idle') or 120))

    # 1. Prefer authoritative next_wakes returned by the frame itself.
    for raw in schedule.get('next_wakes') or []:
        dt = parse_utc_iso(raw)
        if dt is not None and dt + timedelta(seconds=max_idle) >= now:
            return dt

    # 2. If Stillroom was stopped longer than the 5 cached wakes, extrapolate cleanly.
    if not schedule.get('enabled') or schedule.get('synced_at') is None:
        return None
    frame_offset = schedule.get('frame_offset_minutes')
    if frame_offset is None:
        frame_offset = schedule.get('server_offset_minutes')
    if frame_offset is None:
        frame_offset = server_utc_offset_minutes()
    frame_tz = timezone(timedelta(minutes=frame_offset))
    now_frame = now.astimezone(frame_tz)
    weekdays = set(schedule.get('weekdays') or VALID_WEEKDAYS)

    if schedule.get('mode') == 'interval':
        interval = int(schedule.get('interval_minutes') or 1440)
        midnight = now_frame.replace(hour=0, minute=0, second=0, microsecond=0)
        for day_offset in range(0, 8):
            day_start = midnight + timedelta(days=day_offset)
            day_name = VALID_WEEKDAYS[day_start.weekday()]
            if day_name not in weekdays:
                continue
            minute = 0
            while minute < 1440:
                candidate = day_start + timedelta(minutes=minute)
                cand_utc = candidate.astimezone(timezone.utc)
                if cand_utc + timedelta(seconds=max_idle) >= now:
                    return cand_utc
                minute += interval
        return None

    # Fixed mode: translate configured times with the offset active at last sync.
    sync_server_offset = schedule.get('server_offset_minutes')
    if sync_server_offset is None:
        sync_server_offset = server_utc_offset_minutes()
    frame_times, frame_days = translate_fixed_schedule(
        schedule.get('times') or ['08:00'],
        schedule.get('weekdays') or list(VALID_WEEKDAYS),
        sync_server_offset,
        frame_offset,
    )
    frame_day_set = set(frame_days)
    candidates = []
    for day_offset in range(0, 8):
        day_dt = (now_frame + timedelta(days=day_offset)).replace(second=0, microsecond=0)
        if VALID_WEEKDAYS[day_dt.weekday()] not in frame_day_set:
            continue
        for entry in frame_times:
            hh, mm = (int(part) for part in entry.split(':'))
            cand = day_dt.replace(hour=hh, minute=mm).astimezone(timezone.utc)
            if cand + timedelta(seconds=max_idle) >= now:
                candidates.append(cand)
    return min(candidates) if candidates else None


def sync_frame_schedule(frame, queue_store, on_battery=None):
    """Push the frame's saved Stillroom schedule to /api/wake-schedule.

    Returns dict: {ok, reason, schedule, message, battery_status}.
    """
    frame_id = frame['id']
    schedule = queue_store.get_schedule(frame_id)
    now_utc = datetime.now(timezone.utc)
    srv_offset = server_utc_offset_minutes()

    info = read_info(frame['host'], timeout=3)
    if info is None:
        was_synced = schedule.get('synced_at') is not None
        updated = queue_store.update_schedule(frame_id, {
            'pending_sync': True,
            'sync_error': None,
        })
        if not schedule['enabled'] and not was_synced:
            updated = queue_store.update_schedule(frame_id, {'pending_sync': False})
            return {
                'ok': True,
                'reason': 'disabled_local',
                'schedule': updated,
                'message': 'Scheduled wake is off.',
                'battery_status': None,
            }
        if not was_synced:
            msg = (
                f'Schedule saved locally, but {frame["name"]} is asleep. '
                f'Tap the frame to wake it, then click Sync now so it knows when to wake on its own.'
            )
        else:
            msg = (
                f'Schedule saved locally. {frame["name"]} is asleep — changes will sync '
                f'automatically at the next wake, or tap the frame and click Sync now.'
            )
        return {
            'ok': False,
            'reason': 'asleep',
            'schedule': updated,
            'message': msg,
            'battery_status': None,
        }

    battery_status = None
    if on_battery is not None and info.get('battery') is not None:
        battery_status = on_battery(frame_id, info['battery'])

    firmware = info.get('firmware_version')

    # Right after waking from deep sleep, a frame can answer HTTP a couple of seconds
    # before its NTP clock finishes syncing. Wait briefly and retry once when enabling.
    if schedule['enabled'] and info.get('time_synced') is False:
        time.sleep(TIME_SYNC_RETRY_SECONDS)
        refreshed = read_info(frame['host'], timeout=3)
        if refreshed is not None:
            info = refreshed
            if on_battery is not None and info.get('battery') is not None:
                battery_status = on_battery(frame_id, info['battery'])
        if refreshed is None or info.get('time_synced') is False:
            updated = queue_store.update_schedule(frame_id, {
                'pending_sync': True,
                'sync_error': None,
                'firmware_version': firmware or schedule.get('firmware_version'),
            })
            return {
                'ok': False,
                'reason': 'clock_unsynced',
                'schedule': updated,
                'message': (
                    f'{frame["name"]} just woke up and is still syncing its clock — '
                    f'wait a few seconds and click Sync now.'
                ),
                'battery_status': battery_status,
            }
        now_utc = datetime.now(timezone.utc)

    frame_offset = parse_frame_offset_from_info(info.get('local_time'), now_utc=now_utc)
    if frame_offset is None:
        frame_offset = schedule.get('frame_offset_minutes')
    if frame_offset is None:
        frame_offset = srv_offset

    send_times = schedule['times']
    send_days = schedule['weekdays']
    if schedule['enabled'] and schedule['mode'] == 'fixed':
        send_times, send_days = translate_fixed_schedule(
            schedule['times'], schedule['weekdays'], srv_offset, frame_offset
        )

    try:
        reply = set_wake_schedule(
            frame['host'],
            enabled=schedule['enabled'],
            mode=schedule['mode'],
            times=send_times,
            interval_minutes=schedule['interval_minutes'],
            weekdays=send_days,
            timeout=4,
        )
    except FrameAPIError as exc:
        if exc.status == 404:
            updated = queue_store.update_schedule(frame_id, {
                'pending_sync': False,
                'sync_error': 'firmware_too_old',
                'firmware_version': firmware,
                'next_wakes': [],
            })
            fw_note = f' (firmware {firmware})' if firmware else ''
            return {
                'ok': False,
                'reason': 'firmware_too_old',
                'schedule': updated,
                'message': (
                    f'{frame["name"]}{fw_note} does not support scheduled wakes — '
                    f'please update your frame firmware first.'
                ),
                'battery_status': battery_status,
            }
        updated = queue_store.update_schedule(frame_id, {
            'pending_sync': True,
            'sync_error': None if exc.unreachable else str(exc),
        })
        return {
            'ok': False,
            'reason': 'asleep' if exc.unreachable else 'error',
            'schedule': updated,
            'message': (
                f'{frame["name"]} went back to sleep before syncing — tap it to wake and click Sync now.'
                if exc.unreachable
                else f'Could not update wake schedule on {frame["name"]}: {exc}'
            ),
            'battery_status': battery_status,
        }

    utc_wakes, exact_offset = parse_next_wakes(reply.get('next_wakes'))
    if schedule['enabled'] and reply.get('time_valid') is False and not utc_wakes:
        updated = queue_store.update_schedule(frame_id, {
            'pending_sync': True,
            'sync_error': None,
            'firmware_version': firmware or schedule.get('firmware_version'),
        })
        return {
            'ok': False,
            'reason': 'clock_unsynced',
            'schedule': updated,
            'message': (
                f'{frame["name"]} just woke up and is still syncing its clock — '
                f'wait a few seconds and click Sync now.'
            ),
            'battery_status': battery_status,
        }
    if exact_offset is not None:
        frame_offset = exact_offset
    max_idle = reply.get('max_idle') if type(reply.get('max_idle')) is int and reply['max_idle'] > 0 else 120

    updated = queue_store.update_schedule(frame_id, {
        'pending_sync': False,
        'synced_at': utc_now_iso(),
        'sync_error': None,
        'firmware_version': firmware or schedule.get('firmware_version'),
        'server_offset_minutes': srv_offset,
        'frame_offset_minutes': frame_offset,
        'max_idle': max_idle,
        'next_wakes': utc_wakes,
    })
    return {
        'ok': True,
        'reason': 'synced',
        'schedule': updated,
        'message': (
            f'Wake schedule synced with {frame["name"]}.'
            if schedule['enabled']
            else f'Scheduled wake disabled on {frame["name"]}.'
        ),
        'battery_status': battery_status,
    }


def send_next_queued_image(frame, queue_store, on_battery=None):
    """Send items[0] immediately to an awake frame, advance queue, and refresh battery."""
    frame_id = frame['id']
    item, bin_path = queue_store.peek_next(frame_id)
    if item is None or bin_path is None or not bin_path.is_file():
        return {'ok': False, 'reason': 'empty', 'message': 'No images queued for this frame.'}

    if item.get('screen') and item['screen'] != frame['screen']:
        return {
            'ok': False,
            'reason': 'screen_mismatch',
            'message': (
                f'Next queued image ({item["name"]}) was converted for panel {item["screen"]}, '
                f'not {frame["screen"]}. Remove it or convert it again.'
            ),
        }

    try:
        status, body = upload_bin(frame['host'], bin_path, screen=frame['screen'])
        if not 200 <= status < 300:
            raise ValueError(f'HTTP {status}: {body}')
        rejection = upload_error(body)
        if rejection is not None:
            raise ValueError(rejection)
    except Exception as exc:
        return {
            'ok': False,
            'reason': 'upload_failed',
            'message': f'{frame["name"]} appears asleep or unreachable — tap it to wake, then try again. ({exc})',
        }

    updated_queue = queue_store.advance_after_send(frame_id, item['id'])
    if updated_queue['schedule'].get('last_delivery_error') is not None:
        queue_store.update_schedule(frame_id, {'last_delivery_error': None})
        updated_queue = queue_store.get_frame(frame_id)

    battery_status = None
    info = read_info(frame['host'], timeout=2)
    if info is not None and on_battery is not None and info.get('battery') is not None:
        battery_status = on_battery(frame_id, info['battery'])

    # Opportunistically sync pending schedule changes while the frame is awake.
    schedule = queue_store.get_schedule(frame_id)
    if schedule.get('pending_sync') and schedule.get('sync_error') != 'firmware_too_old':
        sync_frame_schedule(frame, queue_store, on_battery=on_battery)
        updated_queue = queue_store.get_frame(frame_id)

    action = 'rotated to the end of the queue' if item['keep'] else 'removed from the queue'
    return {
        'ok': True,
        'reason': 'sent',
        'item': item,
        'queue': updated_queue,
        'battery_status': battery_status,
        'message': f'Sent "{item["name"]}" to {frame["name"]} ({action}).',
    }


class WakeScheduler:
    """Single lightweight coordinator thread + worker pool for scheduled frame wakes."""

    def __init__(self, get_frames, queue_store, on_battery=None, max_workers=4):
        self._get_frames = get_frames
        self._queue_store = queue_store
        self._on_battery = on_battery
        self._stop = Event()
        self._wakeup = Event()
        self._pool = ThreadPoolExecutor(max_workers=max_workers)
        self._state_lock = Lock()
        self._in_flight = set()
        self._handled_windows = {}   # frame_id -> set of handled wake UTC ISO strings
        self._dst_fallbacks = {}     # frame_id -> list of fallback UTC datetimes
        self._thread = None

    def start(self):
        if self._thread is not None:
            return
        self._thread = Thread(target=self._run, name='stillroom-scheduler', daemon=True)
        self._thread.start()

    def notify(self):
        """Wake the coordinator immediately after any frame/queue/schedule change."""
        self._wakeup.set()

    def stop(self):
        self._stop.set()
        self._wakeup.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._pool.shutdown(wait=True)

    def _collect_targets(self, now_utc):
        """Return list of (frame, wake_dt, max_idle, is_fallback) for frames needing attention."""
        targets = []
        for frame in self._get_frames():
            fid = frame['id']
            queue = self._queue_store.get_frame(fid)
            sched = queue['schedule']
            if sched.get('sync_error') == 'firmware_too_old':
                continue
            needs_action = bool(queue['items']) or sched.get('pending_sync')
            if not needs_action:
                continue
            if not sched.get('enabled') and not sched.get('pending_sync'):
                continue
            max_idle = max(30, int(sched.get('max_idle') or 120))
            wake_dt = extrapolate_next_wake_utc(sched, now_utc=now_utc)
            if wake_dt is not None:
                targets.append((frame, wake_dt, max_idle, False))
            with self._state_lock:
                fallbacks = [fb for fb in self._dst_fallbacks.get(fid, []) if fb + timedelta(seconds=max_idle) >= now_utc]
                if fallbacks:
                    self._dst_fallbacks[fid] = fallbacks
                    for fb in fallbacks:
                        targets.append((frame, fb, max_idle, True))
                elif fid in self._dst_fallbacks:
                    del self._dst_fallbacks[fid]
        return targets

    def _run(self):
        while not self._stop.is_set():
            self._wakeup.clear()
            now_utc = datetime.now(timezone.utc)
            next_sleep = 300.0
            for frame, wake_dt, max_idle, is_fallback in self._collect_targets(now_utc):
                fid = frame['id']
                window_key = wake_dt.replace(microsecond=0).isoformat()
                window_start = wake_dt
                window_end = wake_dt + timedelta(seconds=max_idle)
                with self._state_lock:
                    already_handled = window_key in self._handled_windows.get(fid, set())
                    busy = fid in self._in_flight
                if already_handled or busy:
                    continue
                if window_start <= now_utc <= window_end:
                    with self._state_lock:
                        self._in_flight.add(fid)
                        self._handled_windows.setdefault(fid, set()).add(window_key)
                        if len(self._handled_windows[fid]) > 16:
                            self._handled_windows[fid] = {window_key}
                    self._pool.submit(self._execute_window, dict(frame), wake_dt, max_idle, is_fallback)
                elif now_utc < window_start:
                    delay = (window_start - now_utc).total_seconds()
                    next_sleep = min(next_sleep, max(0.5, delay))
            self._wakeup.wait(timeout=next_sleep)

    def _execute_window(self, frame, wake_dt, max_idle, is_fallback):
        fid = frame['id']
        fname = frame['name']
        deadline = wake_dt + timedelta(seconds=max_idle)
        label = 'DST fallback wake' if is_fallback else 'scheduled wake'
        _log(f'{fname}: {label} window started (until +{max_idle}s).')
        try:
            info = None
            while not self._stop.is_set():
                info = read_info(frame['host'], timeout=2)
                if info is not None:
                    break
                remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
                if remaining <= 0:
                    break
                self._stop.wait(timeout=min(WAKE_POLL_SECONDS, remaining))

            if info is None:
                # Frame did not answer during this window. If this was a primary
                # fixed-time wake, add a single +1h DST fallback probe today.
                sched = self._queue_store.get_schedule(fid)
                pending_item, _ = self._queue_store.peek_next(fid)
                if pending_item is not None:
                    self._queue_store.update_schedule(fid, {
                        'last_delivery_error': {
                            'at': utc_now_iso(),
                            'item_name': pending_item['name'],
                            'message': f'{fname} did not answer during the wake window.',
                        },
                    })
                if not is_fallback and sched.get('enabled') and sched.get('mode') == 'fixed':
                    with self._state_lock:
                        self._dst_fallbacks.setdefault(fid, []).append(wake_dt + timedelta(hours=1))
                    _log(f'{fname}: no response during wake window; scheduled +1h DST fallback probe.')
                else:
                    _log(f'{fname}: no response during {label} window.')
                return

            # Frame is awake! Clear any pending DST fallbacks and record battery.
            with self._state_lock:
                self._dst_fallbacks.pop(fid, None)

            if self._on_battery is not None and info.get('battery') is not None:
                self._on_battery(fid, info['battery'])
            batt = info.get('battery') or {}
            batt_txt = f' (battery {batt["percent"]:g}%)' if 'percent' in batt else ''
            _log(f'{fname}: awake{batt_txt}.')

            # 1. Push the Next queued image if any (retry transiently within the wake window).
            sent_image = False
            item, bin_path = self._queue_store.peek_next(fid)
            if item is not None and bin_path is not None and bin_path.is_file():
                if item.get('screen') and item['screen'] != frame['screen']:
                    msg = f'Panel mismatch ({item["screen"]} vs {frame["screen"]}).'
                    _log(f'{fname}: skipped "{item["name"]}" ({msg})')
                    self._queue_store.update_schedule(fid, {
                        'last_delivery_error': {
                            'at': utc_now_iso(),
                            'item_name': item['name'],
                            'message': msg,
                        },
                    })
                else:
                    min_remaining = MIN_RETRY_REMAINING_BY_SCREEN.get(frame['screen'], DEFAULT_MIN_RETRY_REMAINING)
                    last_err = None
                    for attempt in range(1, UPLOAD_MAX_ATTEMPTS + 1):
                        if self._stop.is_set():
                            break
                        try:
                            status, body = upload_bin(frame['host'], bin_path, screen=frame['screen'])
                            rejection = upload_error(body) if 200 <= status < 300 else f'HTTP {status}: {body[:160]}'
                            if rejection is None:
                                self._queue_store.advance_after_send(fid, item['id'])
                                self._queue_store.update_schedule(fid, {'last_delivery_error': None})
                                action = 'rotated (Keep)' if item['keep'] else 'removed (Once)'
                                _log(f'{fname}: sent "{item["name"]}" on attempt {attempt} -> {action}.')
                                post_info = read_info(frame['host'], timeout=2)
                                if post_info and self._on_battery and post_info.get('battery') is not None:
                                    self._on_battery(fid, post_info['battery'])
                                sent_image = True
                                break
                            err_msg = rejection
                        except Exception as exc:
                            err_msg = str(exc)
                        last_err = err_msg
                        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
                        going_to_sleep = 'sleeping' in err_msg.lower()
                        if going_to_sleep or attempt >= UPLOAD_MAX_ATTEMPTS or remaining - UPLOAD_RETRY_SECONDS < min_remaining:
                            _log(f'{fname}: upload "{item["name"]}" failed on attempt {attempt} ({err_msg}); giving up for this wake.')
                            break
                        wait_s = min(UPLOAD_RETRY_SECONDS, remaining)
                        _log(f'{fname}: upload "{item["name"]}" failed on attempt {attempt} ({err_msg}); retrying in {wait_s:.0f}s.')
                        self._stop.wait(timeout=wait_s)
                    if not sent_image and self._stop.is_set():
                        _log(f'{fname}: upload "{item["name"]}" aborted (server stopping).')
                    elif not sent_image and last_err:
                        self._queue_store.update_schedule(fid, {
                            'last_delivery_error': {
                                'at': utc_now_iso(),
                                'item_name': item['name'],
                                'message': last_err[:240],
                            },
                        })

            # 2. Check clock/DST drift or pending_sync, and refresh next_wakes.
            sched = self._queue_store.get_schedule(fid)
            srv_offset = server_utc_offset_minutes()
            frame_offset = (
                parse_frame_offset_from_info(info.get('local_time'))
                if info.get('time_synced') is not False
                else None
            )
            offset_drifted = (
                sched.get('enabled')
                and sched.get('mode') == 'fixed'
                and (
                    (sched.get('server_offset_minutes') is not None and sched['server_offset_minutes'] != srv_offset)
                    or (frame_offset is not None and sched.get('frame_offset_minutes') is not None and sched['frame_offset_minutes'] != frame_offset)
                )
            )
            if sched.get('pending_sync') or offset_drifted:
                reason = 'DST/clock drift' if offset_drifted else 'pending sync'
                res = sync_frame_schedule(frame, self._queue_store, on_battery=self._on_battery)
                _log(f'{fname}: schedule re-sync ({reason}) -> {res.get("reason")}.')
            else:
                try:
                    live_sched = read_wake_schedule(frame['host'], timeout=3)
                    utc_wakes, exact_offset = parse_next_wakes(live_sched.get('next_wakes'))
                    updates = {'next_wakes': utc_wakes}
                    if exact_offset is not None:
                        updates['frame_offset_minutes'] = exact_offset
                    if type(live_sched.get('max_idle')) is int and live_sched['max_idle'] > 0:
                        updates['max_idle'] = live_sched['max_idle']
                    self._queue_store.update_schedule(fid, updates)
                except FrameAPIError as exc:
                    _log(f'{fname}: could not refresh next_wakes ({exc}).')

            # 3. End the wake window early after a successful scheduled delivery to save battery.
            # Per Fraimic's spec, the frame finishes rendering before sleeping (and ignores /api/sleep if charging).
            if sent_image and not self._stop.is_set():
                if sleep_frame(frame['host']):
                    _log(f'{fname}: sent /api/sleep to save battery.')
        finally:
            with self._state_lock:
                self._in_flight.discard(fid)
            self.notify()
