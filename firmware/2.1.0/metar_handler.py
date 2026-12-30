"""
metar_handler.py - MyAeroGlass ESP32-C5 (Quad Airport)
Fetches METAR data for all 4 airports sequentially and updates per-airport
state in led_ctx['airports'][i].

Each airport tracks its own consecutive_failures counter. api_error on one
airport only affects that airport's 7 LEDs.
"""

import socket
import json
import gc
import time
import machine
import asyncio
import config
import wifi_handler

__version__ = '1.0.0'

METAR_MAX_AGE_MIN   = 75
POLL_INTERVAL_S     = 60
API_ERROR_THRESHOLD = 3

CATEGORY_COLOR = {
    'VFR':  (0,   255, 0),
    'MVFR': (0,   0,   255),
    'IFR':  (255, 0,   0),
    'LIFR': (155, 0,   100),
}
WHITE = (55, 55, 55)


def _parse_obs_age_minutes(obs_time_str: str):
    try:
        date_part, time_part = obs_time_str.rstrip('Z').split('T')
        yr, mo, dy = [int(x) for x in date_part.split('-')]
        hh, mm, ss = [int(x) for x in time_part.split(':')]
        obs_unix = _ymdhms_to_epoch(yr, mo, dy, hh, mm, ss)
        rtc = machine.RTC()
        dt  = rtc.datetime()
        now_unix = _ymdhms_to_epoch(dt[0], dt[1], dt[2], dt[4], dt[5], dt[6])
        return int((now_unix - obs_unix) // 60)
    except Exception as e:
        print('[metar] Age parse error:', e)
        return None


def _ymdhms_to_epoch(yr, mo, dy, hh, mm, ss) -> int:
    DPM = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    days = (yr - 1970) * 365
    days += (yr - 1969) // 4 - (yr - 1901) // 100 + (yr - 1601) // 400
    for m in range(1, mo):
        days += DPM[m]
    if mo > 2 and (yr % 4 == 0 and (yr % 100 != 0 or yr % 400 == 0)):
        days += 1
    days += dy - 1
    return days * 86400 + hh * 3600 + mm * 60 + ss


def _http_get(host: str, port: int, path: str, use_ssl: bool):
    try:
        ai = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        addr = ai[0][-1]
        s = socket.socket()
        s.settimeout(10)
        s.connect(addr)
        if use_ssl:
            try:
                import ssl
                s = ssl.wrap_socket(s, server_hostname=host)
            except ImportError:
                print('[metar] ssl not available — falling back to HTTP')
        request = (
            f'GET {path} HTTP/1.0\r\n'
            f'Host: {host}\r\n'
            f'Connection: close\r\n\r\n'
        )
        s.write(request.encode())
        buf = b''
        while True:
            chunk = s.read(512)
            if not chunk:
                break
            buf += chunk
        s.close()
        if b'\r\n\r\n' in buf:
            return buf.split(b'\r\n\r\n', 1)[1]
        return buf
    except Exception as e:
        print('[metar] HTTP error:', e)
        return None


def _apply_result(apt: dict, category, wspd: int, obs_age_min):
    """Update a single airport dict with parsed METAR data."""
    if obs_age_min is None or obs_age_min > METAR_MAX_AGE_MIN:
        apt['wled']   = True
        apt['wcloop'] = False
        return
    cat = (category or '').upper()
    if cat not in CATEGORY_COLOR:
        apt['wled']   = True
        apt['wcloop'] = False
        return
    apt['wled']       = False
    apt['base_color'] = CATEGORY_COLOR[cat]
    if int(wspd) > 9:
        apt['wspd']   = int(wspd) - 5
        apt['wcloop'] = True
    else:
        apt['wcloop'] = False


async def poll_loop(led_ctx: dict):
    await asyncio.sleep(5)
    consecutive_failures = [0, 0, 0, 0]

    while True:
        if not wifi_handler.is_connected():
            print('[metar] WiFi down — skipping poll')
            await asyncio.sleep(POLL_INTERVAL_S)
            continue

        proto, host, port = config.api_base_url()
        use_ssl  = (proto == 'https')
        airports = led_ctx.get('airports', [{}, {}, {}, {}])

        for i in range(4):
            icao = config.data.get(f'icao{i + 1}', '').upper()
            apt  = airports[i]

            if not icao or not host:
                await asyncio.sleep_ms(100)
                continue

            path = f'/metar/{icao}'
            print(f'[metar] Fetching airport {i + 1} ({icao})')

            try:
                body = _http_get(host, port, path, use_ssl)
                if body:
                    payload     = json.loads(body)
                    d           = payload.get('data', {})
                    category    = d.get('fltCat') or d.get('fltcat')
                    wspd        = int(d.get('wspd', 0))
                    obs_time    = d.get('obsTime', '')
                    obs_age_min = _parse_obs_age_minutes(obs_time) if obs_time else None
                    print(f'[metar] {icao} cat={category} wspd={wspd} age={obs_age_min}min')
                    _apply_result(apt, category, wspd, obs_age_min)

                    cat_str = (category or '').upper()
                    if obs_age_min is not None and obs_age_min > METAR_MAX_AGE_MIN:
                        apt['metar_cat'] = 'STALE'
                    elif cat_str in CATEGORY_COLOR:
                        apt['metar_cat'] = cat_str
                    else:
                        apt['metar_cat'] = ''
                    apt['metar_wspd'] = wspd
                    apt['metar_age']  = obs_age_min

                    consecutive_failures[i] = 0
                    if apt.get('api_error', False):
                        apt['api_error'] = False
                        print(f'[metar] {icao} API reachable — clearing error')
                else:
                    consecutive_failures[i] += 1
                    print(f'[metar] {icao} empty response — failure {consecutive_failures[i]}/{API_ERROR_THRESHOLD}')
                    if consecutive_failures[i] >= API_ERROR_THRESHOLD:
                        apt['api_error'] = True

            except Exception as e:
                consecutive_failures[i] += 1
                print(f'[metar] {icao} error: {e} — failure {consecutive_failures[i]}/{API_ERROR_THRESHOLD}')
                if consecutive_failures[i] >= API_ERROR_THRESHOLD:
                    apt['api_error'] = True

            gc.collect()
            await asyncio.sleep_ms(500)   # brief pause between airports

        await asyncio.sleep(POLL_INTERVAL_S)
