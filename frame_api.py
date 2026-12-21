"""Local HTTP API client for Fraimic frames (no external dependencies).

The image upload flow builds on original work contributed by corrin
(https://github.com/corrin): https://github.com/Fraimic/fraimic_bin_converter/pull/1
"""
import http.client
import json
import math
import re
import urllib.error
import urllib.request

from panels import PANELS, panels_for_bin_size

DEFAULT_UPLOAD_TIMEOUT = 90
MAX_WAKE_TIMES = 4
VALID_INTERVAL_MINUTES = (60, 90, 120, 180, 240, 360, 480, 720, 1440)
VALID_WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


class FrameAPIError(Exception):
    """Error communicating with a Fraimic frame's local HTTP API."""

    def __init__(self, message, *, status=None, code=None, unreachable=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.unreachable = unreachable


def upload_error(body):
    """Return an error string if a 2xx JSON reply indicates rejection, else None."""
    try:
        reply = json.loads(body)
    except ValueError:
        return None
    if isinstance(reply, dict) and (
        reply.get('error')
        or reply.get('success') is False
        or reply.get('status') in ('error', 'failed')
    ):
        return str(reply)
    return None


def _expected_sizes_text():
    return ' or '.join(
        f'{panel.bin_size} bytes ({panel.key}, {panel.width}x{panel.height})'
        for panel in PANELS.values()
    )


def upload_bin(host, bin_path, timeout=DEFAULT_UPLOAD_TIMEOUT, screen=None):
    """POST a .bin to http://<host>/api/image. Return (http_status, body_text)."""
    with open(bin_path, 'rb') as f:
        data = f.read()

    if screen is not None:
        if screen not in PANELS:
            raise ValueError(f'Unknown panel screen: {screen}')
        panel = PANELS[screen]
        if len(data) != panel.bin_size:
            matches = panels_for_bin_size(len(data))
            if len(matches) == 1:
                raise ValueError(
                    f'{bin_path}: BIN is for screen {matches[0].key}, '
                    f'but --screen {screen} was requested'
                )
            raise ValueError(
                f'{bin_path}: expected {panel.bin_size} bytes for screen {screen} '
                f'({panel.width}x{panel.height}), got {len(data)}'
            )
    else:
        matches = panels_for_bin_size(len(data))
        if not matches:
            raise ValueError(f'{bin_path}: expected {_expected_sizes_text()}, got {len(data)}')
        if len(matches) > 1:
            keys = ', '.join(panel.key for panel in matches)
            raise ValueError(
                f'{bin_path}: size {len(data)} bytes matches multiple panels ({keys}); '
                f'specify --screen explicitly'
            )

    req = urllib.request.Request(
        f'http://{host}/api/image',
        data=data,
        method='POST',
        headers={'Content-Type': 'application/octet-stream'},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode('utf-8', 'replace')


def _parse_battery(info):
    battery = info.get('battery') if isinstance(info, dict) else None
    if not isinstance(battery, dict):
        return None
    percent = battery.get('percent')
    if type(percent) not in (int, float) or not 0 <= percent <= 100 or not math.isfinite(percent):
        return None
    charging = battery.get('charging')
    return dict(percent=percent, charging=charging if type(charging) is bool else None)


def read_info(host, timeout=2):
    """Best-effort GET /api/info returning battery, firmware_version and local_time, or None."""
    request = urllib.request.Request(f'http://{host}/api/info', headers={'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            return None
        info = json.loads(raw)
        if not isinstance(info, dict):
            return None
        firmware = info.get('firmware_version')
        device = info.get('device') if isinstance(info.get('device'), dict) else {}
        local_time = device.get('local_time')
        time_synced = device.get('time_synced')
        return {
            'battery': _parse_battery(info),
            'firmware_version': firmware if isinstance(firmware, str) and firmware.strip() else None,
            'local_time': local_time if isinstance(local_time, str) and local_time.strip() else None,
            'time_synced': time_synced if type(time_synced) is bool else None,
        }
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return None


def read_battery(host, timeout=2):
    """One best-effort GET /api/info; no retries, cache or background polling."""
    info = read_info(host, timeout=timeout)
    return info['battery'] if info else None


def battery_message(battery):
    if battery is None:
        return 'Battery level unavailable.'
    suffix = ' · charging' if battery['charging'] is True else ''
    return f'Battery: {battery["percent"]:g}%{suffix} (just checked).'


def _json_request(host, path, method='GET', payload=None, timeout=4):
    headers = {'Accept': 'application/json'}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(f'http://{host}{path}', data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise FrameAPIError('Frame returned an unexpectedly large response.')
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise FrameAPIError('Frame returned an invalid JSON payload.')
        return parsed
    except urllib.error.HTTPError as exc:
        with exc:
            raw = exc.read(4096).decode('utf-8', 'replace')
        code = None
        try:
            err_body = json.loads(raw)
            if isinstance(err_body, dict) and isinstance(err_body.get('error'), str):
                code = err_body['error']
        except ValueError:
            pass
        raise FrameAPIError(
            f'Frame returned HTTP {exc.code}' + (f' ({code})' if code else ''),
            status=exc.code,
            code=code,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise FrameAPIError(f'Frame unreachable: {exc}', unreachable=True) from exc
    except ValueError as exc:
        raise FrameAPIError(f'Invalid JSON from frame: {exc}') from exc


def read_wake_schedule(host, timeout=4):
    """GET http://<host>/api/wake-schedule (requires firmware >= 0.2.31)."""
    return _json_request(host, '/api/wake-schedule', method='GET', timeout=timeout)


def build_wake_schedule_payload(*, enabled, mode='fixed', times=None, interval_minutes=None, weekdays=None):
    """Build a firmware-0.2.31-compatible /api/wake-schedule payload.

    Firmware 0.2.31 rejects combining 'times' and 'interval_minutes' in the same
    request and rejects empty 'times' on disable.
    """
    if not enabled:
        return {'enabled': False}
    days = [d for d in (weekdays or VALID_WEEKDAYS) if d in VALID_WEEKDAYS]
    if not days:
        raise ValueError('Select at least one weekday.')
    if mode == 'interval':
        if type(interval_minutes) is not int or interval_minutes not in VALID_INTERVAL_MINUTES:
            allowed = ', '.join(str(v) for v in VALID_INTERVAL_MINUTES)
            raise ValueError(f'Interval must be one of {allowed} minutes.')
        return {
            'enabled': True,
            'interval_minutes': interval_minutes,
            'weekdays': days,
        }
    if mode == 'fixed':
        cleaned = list(times or [])
        if not cleaned or any(not isinstance(t, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', t) for t in cleaned):
            raise ValueError('Provide at least one wake time in HH:MM format.')
        if len(cleaned) > MAX_WAKE_TIMES:
            raise ValueError(f'Maximum {MAX_WAKE_TIMES} wake times per frame.')
        return {
            'enabled': True,
            'times': cleaned,
            'weekdays': days,
        }
    raise ValueError(f'Unknown schedule mode: {mode}')


def set_wake_schedule(host, *, enabled, mode='fixed', times=None, interval_minutes=None, weekdays=None, timeout=4):
    """POST http://<host>/api/wake-schedule and return the parsed schedule state."""
    payload = build_wake_schedule_payload(
        enabled=enabled,
        mode=mode,
        times=times,
        interval_minutes=interval_minutes,
        weekdays=weekdays,
    )
    return _json_request(host, '/api/wake-schedule', method='POST', payload=payload, timeout=timeout)


def sleep_frame(host, timeout=3):
    """Best-effort POST http://<host>/api/sleep after a scheduled upload to save battery.

    Returns True if the frame accepted deep sleep, False if blocked (e.g. HTTP 409
    charging_cable_connected) or unreachable.
    """
    request = urllib.request.Request(f'http://{host}/api/sleep', data=b'', method='POST')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(4096)
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        exc.close()
        return False
    except (OSError, http.client.HTTPException):
        return False
