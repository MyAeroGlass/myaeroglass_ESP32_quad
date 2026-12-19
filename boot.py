# MyAeroGlass boot.py — OTA rollback recovery. Never overwritten by OTA.
import os

try:
    os.stat('ota_pending')
    print('[boot] OTA flag found — rolling back to previous firmware')
    for entry in os.listdir():
        if entry.endswith('.bak'):
            try:
                os.rename(entry, entry[:-4])
                print('[boot] Restored', entry[:-4])
            except OSError:
                pass
        elif entry.endswith('.tmp'):
            try:
                os.remove(entry)
            except OSError:
                pass
    try:
        os.remove('ota_pending')
    except OSError:
        pass
    print('[boot] Rollback complete')
except OSError:
    pass  # normal boot — no OTA flag present
