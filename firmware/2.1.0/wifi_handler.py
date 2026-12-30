"""
wifi_handler.py - MyAeroGlass ESP32-C5 (Quad Airport)
Dual-band WiFi connection manager with continuous auto-reconnect and RTC sync.

The ESP32-C5 natively supports both 2.4 GHz and 5 GHz (802.11ax / Wi-Fi 6).
No special band-selection code is needed — the driver scans both bands
and connects to the best available AP automatically.

After every successful connection, the RTC is synced from the API's /time
endpoint so that METAR age calculations are accurate.
"""

import network
import asyncio
import socket
import json
import time
import machine
import config

__version__ = '1.1.0'

HOSTNAME = 'myaeroglass-quad'   # reachable as myaeroglass-quad.local (mDNS)

connected = False

# Set True by web_server while it runs a WiFi scan.
paused = False

try:
    network.hostname(HOSTNAME)
except Exception as e:
    print('[wifi] Could not set hostname:', e)

_wlan = network.WLAN(network.STA_IF)


def is_connected() -> bool:
    return _wlan.isconnected()


def _set_rtc_from_unix(unix_ts: int):
    try:
        s  = unix_ts
        ss = s % 60;  s //= 60
        mm = s % 60;  s //= 60
        hh = s % 24;  s //= 24

        days = s
        year = 1970
        while True:
            leap = (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0))
            days_in_year = 366 if leap else 365
            if days < days_in_year:
                break
            days -= days_in_year
            year += 1

        leap = (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0))
        DPM = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        month = 1
        for d in DPM:
            if days < d:
                break
            days -= d
            month += 1
        day = days + 1

        weekday = (unix_ts // 86400 + 3) % 7

        rtc = machine.RTC()
        rtc.datetime((year, month, day, weekday, hh, mm, ss, 0))
        print(f'[wifi] RTC set to {year}-{month:02d}-{day:02d} '
              f'{hh:02d}:{mm:02d}:{ss:02d} UTC')
    except Exception as e:
        print('[wifi] RTC set error:', e)


async def _sync_time():
    proto, host, port = config.api_base_url()
    use_ssl = (proto == 'https')
    path = '/time'

    try:
        ai   = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        addr = ai[0][-1]
        s    = socket.socket()
        s.settimeout(8)
        s.connect(addr)

        if use_ssl:
            try:
                import ssl
                s = ssl.wrap_socket(s, server_hostname=host)
            except ImportError:
                print('[wifi] ssl not available — using HTTP for time sync')

        req = (f'GET {path} HTTP/1.0\r\n'
               f'Host: {host}\r\n'
               f'Connection: close\r\n\r\n')
        s.write(req.encode())

        buf = b''
        while True:
            chunk = s.read(512)
            if not chunk:
                break
            buf += chunk
        s.close()

        if b'\r\n\r\n' in buf:
            body = buf.split(b'\r\n\r\n', 1)[1]
        else:
            body = buf

        payload = json.loads(body)
        unix_ts = payload.get('unix')
        if unix_ts:
            _set_rtc_from_unix(int(unix_ts))
        else:
            print('[wifi] /time response missing unix field')

    except Exception as e:
        print('[wifi] Time sync error:', e)


async def connect() -> bool:
    global connected

    ssid = config.data.get('ssid', '')
    pwd  = config.data.get('password', '')

    if not ssid:
        print('[wifi] No SSID configured — cannot connect.')
        connected = False
        return False

    try:
        network.hostname(HOSTNAME)
    except Exception:
        pass
    try:
        _wlan.active(False)
        await asyncio.sleep_ms(500)
        _wlan.active(True)
        await asyncio.sleep_ms(500)
    except Exception as e:
        print('[wifi] Interface reset error:', e)

    if _wlan.isconnected():
        connected = True
        try:
            _wlan.config(pm=0)
        except Exception:
            pass
        print('[wifi] Already connected:', _wlan.ifconfig()[0])
        await _sync_time()
        return True

    print(f'[wifi] Connecting to "{ssid}" (dual-band auto)...')
    try:
        _wlan.connect(ssid, pwd)
    except Exception as e:
        print('[wifi] Connect error:', e)
        connected = False
        return False

    deadline = time.ticks_add(time.ticks_ms(), 15_000)
    while time.ticks_diff(deadline, time.ticks_ms()) > 0:
        if _wlan.isconnected():
            connected = True
            try:
                _wlan.config(pm=0)
            except Exception:
                pass
            ip = _wlan.ifconfig()[0]
            print(f'[wifi] Connected! IP: {ip}')
            await _sync_time()
            return True
        await asyncio.sleep_ms(300)

    connected = False
    print('[wifi] Connection attempt timed out.')
    return False


async def reconnect_loop(led_ctx: dict):
    global connected
    RETRY_INTERVAL_S = 10

    while True:
        try:
            if paused:
                await asyncio.sleep_ms(500)
                continue
            if not _wlan.isconnected():
                connected = False
                led_ctx['rloop'] = True
                print('[wifi] Connection lost — attempting reconnect...')

                ok = await connect()
                if ok:
                    led_ctx['rloop'] = False
                    print('[wifi] Reconnected.')
                else:
                    for _ in range(RETRY_INTERVAL_S * 10):
                        await asyncio.sleep_ms(100)
            else:
                connected = True
                if led_ctx.get('rloop'):
                    led_ctx['rloop'] = False
                await asyncio.sleep_ms(2_000)

        except OSError as e:
            print(f'[wifi] OSError in reconnect loop: {e} — resetting interface...')
            connected = False
            led_ctx['rloop'] = True
            try:
                _wlan.active(False)
                await asyncio.sleep(2)
                _wlan.active(True)
                await asyncio.sleep(1)
            except Exception:
                pass
            await asyncio.sleep(RETRY_INTERVAL_S)

        except Exception as e:
            print(f'[wifi] Unexpected error in reconnect loop: {e}')
            await asyncio.sleep(RETRY_INTERVAL_S)
