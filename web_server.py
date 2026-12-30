"""
web_server.py - MyAeroGlass ESP32-C5 (Quad Airport)
The control web app. Served by the device itself on port 80:
  - AP mode:   http://192.168.4.1              (always available)
  - Home WiFi: http://myaeroglass-quad.local   (mDNS; or the device IP)

Routes:
  GET  /                 -> index.html
  GET  /api/status       -> everything the page needs to display
  POST /api/scan         -> start a WiFi scan in the background
  GET  /api/scan         -> {"scanning": bool, "networks": [...], "error": str|null}
  POST /api/wifi         -> {"ssid": str, "password": str}
  POST /api/airports     -> {"airports": ["KMIC", "KORD", "KATL", "KDFW"]}
  POST /api/api          -> {"api": "host", "sec": bool}
  POST /api/brightness   -> {"level": 0-10}
  POST /api/schedule     -> {"entries": [{"time": "HH:MM", "level": 0-10}]}
  POST /api/mode         -> {"mode": "weather"|"solid"|"pattern", ...}

No authentication beyond the AP password.
Schedule times are UTC on the device. The browser converts to and from local time.
"""

import asyncio
import json
import gc
import os
import network
import machine
import config
import wifi_handler
import ota_handler

__version__ = '1.0.0'

PORT      = 80
MAX_BODY  = 1024
PAGE_FILE = 'index.html'

_led_ctx = None
_leds    = None
_fw      = '?'
_wdt     = None

_scan = {'scanning': False, 'networks': [], 'error': None}


# ── HTTP helpers ──────────────────────────────────────────────────────────────

_REASONS = {200: 'OK', 400: 'Bad Request', 404: 'Not Found',
            413: 'Payload Too Large', 500: 'Server Error'}


def _header(code, ctype, length):
    return ('HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n'
            'Cache-Control: no-store\r\nConnection: close\r\n\r\n'
            % (code, _REASONS.get(code, 'OK'), ctype, length)).encode()


async def _send(writer, code, ctype, body):
    if isinstance(body, str):
        body = body.encode()
    writer.write(_header(code, ctype, len(body)))
    writer.write(body)
    await writer.drain()


async def _send_json(writer, obj, code=200):
    await _send(writer, code, 'application/json', json.dumps(obj))


async def _send_error(writer, code, msg):
    await _send_json(writer, {'ok': False, 'error': msg}, code)


async def _send_page(writer):
    try:
        size = os.stat(PAGE_FILE)[6]
        f = open(PAGE_FILE, 'rb')
    except OSError:
        await _send(writer, 500, 'text/plain', 'index.html is missing on the device.')
        return
    try:
        writer.write(_header(200, 'text/html; charset=utf-8', size))
        while True:
            chunk = f.read(512)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    finally:
        f.close()


# ── Status ────────────────────────────────────────────────────────────────────

def _status() -> dict:
    sta = network.WLAN(network.STA_IF)
    ok  = sta.isconnected()
    try:
        dt = machine.RTC().datetime()
        utc = '%02d:%02d' % (dt[4], dt[5])
        clock_ok = dt[0] >= 2024
    except Exception:
        utc, clock_ok = '', False

    sched   = config.data.get('brightness_schedule', {})
    entries = sched.get('entries', []) if isinstance(sched, dict) else []

    airports_status = []
    raw_airports = _led_ctx.get('airports', [{}, {}, {}, {}]) if _led_ctx else [{}, {}, {}, {}]
    for i in range(4):
        icao = config.data.get(f'icao{i + 1}', '')
        apt  = raw_airports[i] if i < len(raw_airports) else {}
        airports_status.append({
            'icao':       icao,
            'metar_cat':  apt.get('metar_cat',  ''),
            'metar_wspd': apt.get('metar_wspd', 0),
            'metar_age':  apt.get('metar_age',  None),
            'api_error':  bool(apt.get('api_error', False)),
        })

    return {
        'fw':        _fw,
        'host':      wifi_handler.HOSTNAME + '.local',
        'connected': ok,
        'ip':        sta.ifconfig()[0] if ok else '',
        'ssid':      config.data.get('ssid', ''),
        'hostname':  config.data.get('hostname', wifi_handler.HOSTNAME),
        'api':       config.data.get('api', ''),
        'sec':       bool(config.data.get('sec', True)),
        'bri':       int(_led_ctx.get('bri_index', 10)) if _led_ctx else 10,
        'schedule':  entries,
        'utc':       utc,
        'clock_ok':  clock_ok,
        'scanning':  _scan['scanning'],
        'mode':         _led_ctx.get('display_mode',  'weather')       if _led_ctx else 'weather',
        'pattern_type': _led_ctx.get('pattern_type', 'rainbow_chase') if _led_ctx else 'rainbow_chase',
        'airports':  airports_status,
        'update_available': bool(_led_ctx.get('update_available', False)) if _led_ctx else False,
        'update_version':   _led_ctx.get('update_version', '')            if _led_ctx else '',
        'ota_state':        _led_ctx.get('ota_state',  'idle')            if _led_ctx else 'idle',
        'ota_progress':     int(_led_ctx.get('ota_progress', 0))          if _led_ctx else 0,
        'ota_error':        _led_ctx.get('ota_error',  None)              if _led_ctx else None,
    }


# ── WiFi scan (background) ────────────────────────────────────────────────────

async def _scan_task():
    st = _scan
    st['scanning'] = True
    st['networks'] = []
    st['error']    = None
    wifi_handler.paused = True
    try:
        await asyncio.sleep_ms(300)
        sta = network.WLAN(network.STA_IF)
        sta.active(True)
        if sta.isconnected():
            sta.disconnect()
            await asyncio.sleep_ms(500)
        await asyncio.sleep_ms(200)
        raw = sta.scan()
        seen = {}
        for entry in raw:
            try:
                ssid = entry[0].decode('utf-8', 'ignore').strip()
                if not ssid or len(ssid) > 32:
                    continue
                rssi = entry[3]
                if ssid not in seen or rssi > seen[ssid]['rssi']:
                    seen[ssid] = {'ssid': ssid, 'rssi': rssi, 'secure': entry[4] != 0}
            except Exception:
                continue
        nets = sorted(seen.values(), key=lambda x: x['rssi'], reverse=True)
        st['networks'] = nets[:20]
        print('[web] Scan found', len(nets), 'networks')
    except Exception as e:
        print('[web] Scan error:', e)
        st['error'] = str(e)
    finally:
        wifi_handler.paused = False
        st['scanning'] = False
        gc.collect()


async def _reconnect_soon():
    await asyncio.sleep_ms(1500)
    try:
        network.WLAN(network.STA_IF).disconnect()
        print('[web] New WiFi credentials saved, reconnecting')
    except Exception as e:
        print('[web] Disconnect error:', e)


async def _reboot_soon():
    await asyncio.sleep_ms(2000)
    machine.reset()


# ── POST handlers ─────────────────────────────────────────────────────────────

def _parse(body: bytes) -> dict:
    try:
        d = json.loads(body)
    except Exception:
        raise ValueError('Invalid JSON')
    if not isinstance(d, dict):
        raise ValueError('Invalid JSON')
    return d


def _post_wifi(d: dict) -> dict:
    ssid = str(d.get('ssid', '')).strip()
    if not ssid or len(ssid) > 32:
        raise ValueError('Network name must be 1 to 32 characters')
    patch = {'ssid': ssid}
    if 'password' in d:
        pwd = str(d['password'])
        if len(pwd) > 63:
            raise ValueError('Password is too long')
        patch['password'] = pwd
    config.update(patch)
    asyncio.create_task(_reconnect_soon())
    return {'ok': True}


def _post_airports(d: dict) -> dict:
    icao_list = d.get('airports', [])
    if not isinstance(icao_list, list) or len(icao_list) != 4:
        raise ValueError('Expected 4 airport codes')
    patch  = {}
    result = []
    for i, icao in enumerate(icao_list):
        icao = str(icao).strip().upper()
        if icao and not (3 <= len(icao) <= 4 and
                         all('A' <= c <= 'Z' or '0' <= c <= '9' for c in icao)):
            raise ValueError(f'Invalid airport code: {icao}')
        patch[f'icao{i + 1}'] = icao
        if _led_ctx is not None:
            apt = _led_ctx['airports'][i]
            apt['metar_cat']  = ''
            apt['metar_wspd'] = 0
            apt['metar_age']  = None
        result.append(icao)
    config.update(patch)
    return {'ok': True, 'airports': result}


def _post_api(d: dict) -> dict:
    host = str(d.get('api', '')).strip()
    for prefix in ('https://', 'http://'):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    host = host.strip('/')
    if not host or ' ' in host or len(host) > 100:
        raise ValueError('Enter a valid API hostname')
    sec = bool(d.get('sec', True))
    config.update({'api': host, 'sec': sec})
    return {'ok': True, 'api': host, 'sec': sec}


async def _post_brightness(d: dict) -> dict:
    try:
        level = int(d.get('level'))
    except Exception:
        raise ValueError('Brightness level must be a number')
    level = max(0, min(10, level))
    if _leds is not None:
        await _leds.update_brightness(level, _led_ctx)
    else:
        config.update({'bri_index': level})
    return {'ok': True, 'bri': level}


_MODE_COLORS = {
    'white':  (255, 255, 255),
    'red':    (255, 0,   0),
    'green':  (0,   255, 0),
    'blue':   (0,   0,   255),
    'orange': (255, 128, 0),
    'purple': (155, 0,   100),
    'cyan':   (0,   200, 200),
}


def _post_mode(d: dict) -> dict:
    mode = str(d.get('mode', 'weather')).lower()
    if mode not in ('weather', 'solid', 'pattern'):
        raise ValueError('Unknown display mode')
    if _led_ctx is None:
        raise ValueError('LED not ready')
    _led_ctx['display_mode'] = mode
    if mode == 'solid':
        color = str(d.get('color', 'white')).lower()
        if color not in _MODE_COLORS:
            raise ValueError('Unknown color')
        _led_ctx['display_color'] = _MODE_COLORS[color]
    elif mode == 'pattern':
        ptype = str(d.get('pattern', 'rainbow_chase')).lower()
        if ptype not in ('rainbow_chase', 'rainbow_fade', 'christmas', 'demo'):
            raise ValueError('Unknown pattern')
        _led_ctx['pattern_type'] = ptype
    return {'ok': True, 'mode': mode}


def _post_hostname(d: dict) -> dict:
    name = str(d.get('hostname', '')).strip().lower()
    if not name or len(name) > 32:
        raise ValueError('Hostname must be 1 to 32 characters')
    if not all(('a' <= c <= 'z') or ('0' <= c <= '9') or c == '-' for c in name):
        raise ValueError('Hostname may only contain letters, numbers, and hyphens')
    if name.startswith('-') or name.endswith('-'):
        raise ValueError('Hostname cannot start or end with a hyphen')
    config.update({'hostname': name})
    wifi_handler.HOSTNAME = name
    try:
        network.hostname(name)
    except Exception:
        pass
    asyncio.create_task(_reboot_soon())
    return {'ok': True, 'hostname': name}


def _post_schedule(d: dict) -> dict:
    entries = d.get('entries', [])
    if not isinstance(entries, list) or len(entries) > 6:
        raise ValueError('At most 6 schedule entries are allowed')
    valid = []
    for e in entries:
        try:
            t = str(e['time'])
            h, m = t.split(':')
            h, m = int(h), int(m)
            level = int(e['level'])
        except Exception:
            raise ValueError('Each entry needs a time (HH:MM) and a level')
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError('Time out of range')
        valid.append({'time': '%02d:%02d' % (h, m), 'level': max(0, min(10, level))})
    config.update({'brightness_schedule': {'entries': valid}})
    print('[web] Schedule saved:', valid)
    return {'ok': True, 'schedule': valid}


# ── Client handler ────────────────────────────────────────────────────────────

async def _serve(reader, writer):
    line = (await reader.readline()).decode('utf-8', 'ignore').strip()
    parts = line.split()
    if len(parts) < 2:
        return
    method, path = parts[0], parts[1].split('?', 1)[0]

    headers = {}
    while True:
        h = (await reader.readline()).decode('utf-8', 'ignore').strip()
        if not h:
            break
        if ':' in h:
            k, v = h.split(':', 1)
            headers[k.strip().lower()] = v.strip()

    body = b''
    if method == 'POST':
        try:
            cl = int(headers.get('content-length', '0') or 0)
        except ValueError:
            cl = 0
        if cl > MAX_BODY:
            await _send_error(writer, 413, 'Request too large')
            return
        if cl:
            body = await reader.readexactly(cl)

    print('[web]', method, path)

    if method == 'GET':
        if path in ('/', '/index.html'):
            await _send_page(writer)
        elif path == '/api/status':
            await _send_json(writer, _status())
        elif path == '/api/scan':
            await _send_json(writer, _scan)
        elif path == '/api/crashlog':
            try:
                with open('crash.log', 'r') as f:
                    log = f.read()
            except OSError:
                log = ''
            await _send_json(writer, {'log': log})
        else:
            await _send_error(writer, 404, 'Not found')
        return

    if method == 'POST':
        try:
            if path == '/api/scan':
                if not _scan['scanning']:
                    _scan['scanning'] = True
                    asyncio.create_task(_scan_task())
                await _send_json(writer, {'ok': True, 'scanning': True})
                return
            d = _parse(body)
            if _led_ctx is not None and '_tz' in d:
                try:
                    _led_ctx['tz_offset_min'] = int(d['_tz'])
                except (ValueError, TypeError):
                    pass
            if path == '/api/wifi':
                res = _post_wifi(d)
            elif path == '/api/airports':
                res = _post_airports(d)
            elif path == '/api/api':
                res = _post_api(d)
            elif path == '/api/brightness':
                res = await _post_brightness(d)
            elif path == '/api/schedule':
                res = _post_schedule(d)
            elif path == '/api/hostname':
                res = _post_hostname(d)
            elif path == '/api/mode':
                res = _post_mode(d)
            elif path == '/api/ota/check':
                if _led_ctx and _led_ctx.get('ota_state', 'idle') == 'idle':
                    asyncio.create_task(ota_handler.check_for_update(_led_ctx))
                res = {'ok': True}
            elif path == '/api/ota/apply':
                if _led_ctx is None:
                    raise ValueError('LED context not ready')
                state = _led_ctx.get('ota_state', 'idle')
                if state not in ('idle', 'error'):
                    raise ValueError('Update already in progress')
                if not _led_ctx.get('update_available'):
                    raise ValueError('No update available — run a check first')
                asyncio.create_task(ota_handler.apply_update(_led_ctx))
                res = {'ok': True}
            else:
                await _send_error(writer, 404, 'Not found')
                return
            await _send_json(writer, res)
        except ValueError as e:
            await _send_error(writer, 400, str(e))
        return

    await _send_error(writer, 404, 'Not found')


async def _handle_client(reader, writer):
    try:
        await asyncio.wait_for(_serve(reader, writer), 20)
    except Exception as e:
        print('[web] Handler error:', e)
        try:
            await _send_error(writer, 500, 'Internal error')
        except Exception:
            pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        gc.collect()


# ── Server start ──────────────────────────────────────────────────────────────

async def start(led_ctx=None, leds=None, fw='?', wdt=None):
    global _led_ctx, _leds, _fw, _wdt
    _led_ctx, _leds, _fw, _wdt = led_ctx, leds, fw, wdt
    srv = await asyncio.start_server(_handle_client, '0.0.0.0', PORT)
    print('[web] Server running on port %d (AP: 192.168.4.1, home: http://%s.local)'
          % (PORT, wifi_handler.HOSTNAME))
    await srv.wait_closed()
