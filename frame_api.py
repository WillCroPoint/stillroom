"""Local HTTP API client for Fraimic frames (no external dependencies).

The image upload flow builds on original work contributed by corrin
(https://github.com/corrin): https://github.com/Fraimic/fraimic_bin_converter/pull/1
"""
import http.client
import json
import math
import urllib.error
import urllib.request

from panels import PANELS, panels_for_bin_size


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


def upload_bin(host, bin_path, timeout=30, screen=None):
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


def read_battery(host, timeout=2):
    """One best-effort GET /api/info; no retries, cache or background polling."""
    request = urllib.request.Request(f'http://{host}/api/info', headers={'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            return None
        info = json.loads(raw)
        battery = info.get('battery') if isinstance(info, dict) else None
        if not isinstance(battery, dict):
            return None
        percent = battery.get('percent')
        if type(percent) not in (int, float) or not 0 <= percent <= 100 or not math.isfinite(percent):
            return None
        charging = battery.get('charging')
        return dict(percent=percent, charging=charging if type(charging) is bool else None)
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return None


def battery_message(battery):
    if battery is None:
        return 'Battery level unavailable.'
    suffix = ' · charging' if battery['charging'] is True else ''
    return f'Battery: {battery["percent"]:g}%{suffix} (just checked).'
