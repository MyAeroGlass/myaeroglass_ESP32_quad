"""
make_manifest.py - MyAeroGlass Signature Edition
Run from the repo root after updating firmware files.
Reads __version__ from main.py, copies OTA files to firmware/<version>/,
and rewrites firmware/latest with fresh SHA-256 hashes.

Usage:  python3 make_manifest.py
Then:   git add firmware/ && git commit && git push
"""

import hashlib
import json
import os
import re
import shutil

OTA_FILES = [
    'main.py', 'web_server.py', 'led_handler.py', 'metar_handler.py',
    'wifi_handler.py', 'scheduler.py', 'config.py', 'ota_handler.py', 'index.html',
]


def get_version():
    with open('main.py', 'r') as f:
        for line in f:
            m = re.match(r"__version__\s*=\s*'([^']+)'", line)
            if m:
                return m.group(1)
    raise ValueError('__version__ not found in main.py')


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(4096), b''):
            h.update(chunk)
    return h.hexdigest()


version = get_version()
out_dir = os.path.join('firmware', version)
os.makedirs(out_dir, exist_ok=True)

entries = []
for fname in OTA_FILES:
    dst = os.path.join(out_dir, fname)
    shutil.copy2(fname, dst)
    entries.append({
        'name':   fname,
        'sha256': sha256(dst),
        'size':   os.path.getsize(dst),
    })
    print(f'  {fname}  {entries[-1]["sha256"][:16]}...  {entries[-1]["size"]} bytes')

manifest = {'version': version, 'files': entries}
with open(os.path.join('firmware', 'latest'), 'w') as f:
    json.dump(manifest, f)

print(f'\nManifest written: firmware/latest  (version {version})')
print(f'Files copied to: firmware/{version}/')
print('\nNext steps:')
print('  git add firmware/')
print('  git commit -m "Release firmware v' + version + '"')
print('  git push')
