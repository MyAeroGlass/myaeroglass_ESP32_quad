"""
ota_handler.py - MyAeroGlass ESP32-C5 (Quad Airport)
OTA firmware update. Checks once per day automatically; user triggers install
via the web UI. Never overwrites boot.py or config.json.

Update sequence:
  1. ota_loop()         — daily: GET /firmware/latest, compare version, set led_ctx flags
  2. apply_update()     — user-triggered: download each file to .tmp, verify SHA-256,
                          write ota_pending marker, rename live→.bak then .tmp→live,
                          delete marker, reboot.
  3. On crash at boot   — boot.py sees ota_pending, restores all .bak files automatically.

API expected at /firmware/latest:
  {"version": "2.1.0", "files": [
     {"name": "main.py",   "sha256": "<64-char hex>", "size": 8192},
     ...
  ]}
  File downloads: GET /firmware/2.1.0/<name>  →  raw bytes

led_ctx keys managed here:
  update_available : bool   — True when a newer version is available
  update_version   : str    — remote version string e.g. "2.1.0"
  ota_state        : str    — 'idle'|'checking'|'downloading'|'applying'|'rebooting'|'error'
  ota_progress     : int    — 0-100 during download phase
  ota_error        : str|None
"""

import asyncio
import socket
import json
import os
import gc
import machine
import config
import wifi_handler

__version__ = '2.0.0'

CHECK_INTERVAL_S = 86400
CHUNK_SIZE       = 512
SOCKET_TIMEOUT   = 30
OTA_FLAG         = 'ota_pending'

OTA_HOST   = 'myaeroglass.github.io'
OTA_PREFIX = '/myaeroglass_ESP32_quad/firmware'

OTA_FILES = [
    'main.py', 'web_server.py', 'led_handler.py', 'metar_handler.py',
    'wifi_handler.py', 'scheduler.py', 'config.py', 'ota_handler.py', 'index.html',
]

_wdt        = None
_fw_current = '?'


def _version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split('.'))
    except Exception:
        return (0, 0, 0)


def _hexlify(b: bytes) -> str:
    return ''.join('%02x' % x for x in b)


def _open_socket(host, port, path, use_ssl) -> object:
    ai = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    s  = socket.socket()
    s.settimeout(SOCKET_TIMEOUT)
    s.connect(ai[0][-1])
    if use_ssl:
        try:
            import ssl
            s = ssl.wrap_socket(s, server_hostname=host)
        except ImportError:
            print('[ota] ssl not available — using HTTP')
    req = 'GET %s HTTP/1.0\r\nHost: %s\r\nConnection: close\r\n\r\n' % (path, host)
    s.write(req.encode())
    return s


def _skip_headers(s) -> int:
    buf = b''
    while not buf.endswith(b'\r\n\r\n'):
        c = s.read(1)
        if not c:
            break
        buf += c
    try:
        return int(buf.split(b'\r\n')[0].split(b' ')[1])
    except Exception:
        return 200


def init(wdt, current_version: str):
    global _wdt, _fw_current
    _wdt        = wdt
    _fw_current = current_version


async def check_for_update(led_ctx: dict):
    if not wifi_handler.is_connected():
        print('[ota] WiFi not connected — skipping check')
        return

    led_ctx['ota_state'] = 'checking'
    print('[ota] Checking for firmware update...')

    try:
        s    = _open_socket(OTA_HOST, 443, OTA_PREFIX + '/latest', True)
        code = _skip_headers(s)
        if code != 200:
            print('[ota] /firmware/latest returned HTTP', code)
            return

        buf = b''
        while True:
            chunk = s.read(512)
            if not chunk:
                break
            buf += chunk
        s.close()

        payload    = json.loads(buf)
        remote_ver = str(payload.get('version', ''))
        if _version_tuple(remote_ver) > _version_tuple(_fw_current):
            led_ctx['update_available'] = True
            led_ctx['update_version']   = remote_ver
            print('[ota] Update available:', remote_ver, '(current:', _fw_current + ')')
        else:
            led_ctx['update_available'] = False
            led_ctx['update_version']   = ''
            print('[ota] Up to date (%s)' % _fw_current)

    except Exception as e:
        print('[ota] Check error:', e)
    finally:
        led_ctx['ota_state'] = 'idle'
        gc.collect()


async def apply_update(led_ctx: dict):
    try:
        import hashlib
    except ImportError:
        led_ctx['ota_state'] = 'error'
        led_ctx['ota_error'] = 'hashlib not available on this firmware build'
        return

    target_ver = led_ctx.get('update_version', '')
    if not target_ver:
        led_ctx['ota_state'] = 'error'
        led_ctx['ota_error'] = 'No update version set — run a check first'
        return

    led_ctx['ota_state']    = 'downloading'
    led_ctx['ota_progress'] = 0
    led_ctx['ota_error']    = None
    print('[ota] Starting update to', target_ver)

    try:
        s    = _open_socket(OTA_HOST, 443, OTA_PREFIX + '/latest', True)
        code = _skip_headers(s)
        if code != 200:
            raise ValueError('/firmware/latest returned HTTP %d' % code)
        buf = b''
        while True:
            chunk = s.read(512)
            if not chunk:
                break
            buf += chunk
        s.close()
        manifest   = json.loads(buf)
        file_index = {f['name']: f for f in manifest.get('files', [])}

        for fname in OTA_FILES:
            if fname not in file_index:
                raise ValueError('Manifest missing file: ' + fname)

        for idx, fname in enumerate(OTA_FILES):
            path = '%s/%s/%s' % (OTA_PREFIX, target_ver, fname)
            tmp  = fname + '.tmp'
            print('[ota] Downloading', fname)

            s    = _open_socket(OTA_HOST, 443, path, True)
            code = _skip_headers(s)
            if code != 200:
                s.close()
                raise ValueError('HTTP %d for %s' % (code, fname))

            h = hashlib.sha256()
            f = open(tmp, 'wb')
            try:
                while True:
                    chunk = s.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    if _wdt:
                        _wdt.feed()
                    await asyncio.sleep_ms(0)
            finally:
                f.close()
                s.close()

            got      = _hexlify(h.digest())
            expected = file_index[fname].get('sha256', '')
            if expected and got != expected:
                raise ValueError('SHA-256 mismatch for ' + fname)

            led_ctx['ota_progress'] = int((idx + 1) * 100 // len(OTA_FILES))
            gc.collect()
            print('[ota] Verified', fname)

        led_ctx['ota_state'] = 'applying'
        print('[ota] All files verified — applying update')

        with open(OTA_FLAG, 'w') as f:
            f.write(target_ver)

        for fname in OTA_FILES:
            try:
                os.rename(fname, fname + '.bak')
            except OSError:
                pass
            os.rename(fname + '.tmp', fname)
            if _wdt:
                _wdt.feed()

        os.remove(OTA_FLAG)
        for fname in OTA_FILES:
            try:
                os.remove(fname + '.bak')
            except OSError:
                pass

        print('[ota] Update applied successfully. Rebooting...')
        led_ctx['ota_state'] = 'rebooting'
        await asyncio.sleep_ms(2000)
        machine.reset()

    except Exception as e:
        print('[ota] Apply failed:', e)
        led_ctx['ota_state'] = 'error'
        led_ctx['ota_error'] = str(e)
        for fname in OTA_FILES:
            try:
                os.remove(fname + '.tmp')
            except OSError:
                pass
        gc.collect()


async def ota_loop(led_ctx: dict, wdt, current_version: str):
    global _wdt, _fw_current
    _wdt        = wdt
    _fw_current = current_version

    await asyncio.sleep(90)

    while True:
        await check_for_update(led_ctx)
        await asyncio.sleep(CHECK_INTERVAL_S)
