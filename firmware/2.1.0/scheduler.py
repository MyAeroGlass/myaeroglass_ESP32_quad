"""
scheduler.py - MyAeroGlass ESP32-C5 (Quad Airport)
Brightness schedule. Identical logic to the single-airport version.

Schedule format in config.json:
  {"entries": [{"time": "HH:MM", "level": 0-10}, ...]}   up to 6 entries
Times are UTC (the device RTC is UTC, synced from the API /time endpoint).
The web app converts local time to and from UTC in the browser.

Behavior:
  - Checks every 60 s (sleeps first).
  - At boot, last_scheduled_level is initialised to the currently active level.
  - When the schedule moves to a new level, it is ALWAYS applied and any manual
    override is cleared.
  - If the user changed brightness manually (button or web app), that level is
    held until the next schedule transition.
  - If nothing was changed manually but brightness drifted, it is restored.
"""

import asyncio
import machine
import config

__version__ = '1.0.0'


def _current_minutes() -> int:
    try:
        dt = machine.RTC().datetime()
        return dt[4] * 60 + dt[5]
    except Exception:
        return -1


def _to_min(t: str) -> int:
    h, m = t.split(':')
    return int(h) * 60 + int(m)


def _active_schedule_level(entries: list):
    if not entries:
        return None
    now = _current_minutes()
    if now < 0:
        return None

    sorted_entries = sorted(entries, key=lambda e: _to_min(e['time']))
    active = sorted_entries[-1]
    for e in sorted_entries:
        if _to_min(e['time']) <= now:
            active = e
    return int(active['level'])


async def scheduler_loop(led_ctx: dict, leds=None):
    await asyncio.sleep(8)

    sched   = config.data.get('brightness_schedule', {})
    entries = sched.get('entries', []) if isinstance(sched, dict) else []
    last_scheduled_level = _active_schedule_level(entries) if entries else -1
    last_seen_bri        = led_ctx.get('bri_index', -1)
    manual_override      = False

    print(f'[sched] Scheduler initialized, active level: {last_scheduled_level}')

    while True:
        await asyncio.sleep(60)
        try:
            sched   = config.data.get('brightness_schedule', {})
            entries = sched.get('entries', []) if isinstance(sched, dict) else []

            if entries:
                scheduled_level = _active_schedule_level(entries)

                if scheduled_level is not None:
                    current_bri = led_ctx.get('bri_index', -1)

                    if (last_seen_bri != -1 and
                        current_bri != last_seen_bri and
                        current_bri != last_scheduled_level):
                        manual_override = True
                        print(f'[sched] Manual override detected at level {current_bri}')

                    if scheduled_level != last_scheduled_level:
                        if leds is not None:
                            await leds.update_brightness(scheduled_level, led_ctx)
                        last_scheduled_level = scheduled_level
                        manual_override      = False
                        print(f'[sched] Transition → level {scheduled_level}')
                    elif manual_override:
                        print(f'[sched] Holding manual override at level {current_bri}')
                    else:
                        if current_bri != scheduled_level:
                            if leds is not None:
                                await leds.update_brightness(scheduled_level, led_ctx)
                            print(f'[sched] Restored level {scheduled_level}')

                    last_seen_bri = led_ctx.get('bri_index', -1)

        except Exception as e:
            print('[sched] Scheduler error:', e)
