# led_handler.py - MyAeroGlass ESP32-C5 (Quad Airport)
# GPIO4 → NeoPixel data (28-LED chain: 4 airports × 7 LEDs)
# GPIO27 → Onboard RGB LED (status mirror)
#
# LED groups: airport 1 = LEDs 0-6, airport 2 = 7-13, airport 3 = 14-20, airport 4 = 21-27
# WiFi-lost blink (rloop) affects all 28 LEDs.
# Pattern and solid modes affect all 28 LEDs.
# Weather mode: each airport group is independent.

import time
import asyncio
import machine
import neopixel
import config

__version__ = '1.0.0'

LED_PIN        = 4
NUM_LEDS       = 28
LEDS_PER_GROUP = 7
NUM_AIRPORTS   = 4
BOARD_LED_PIN  = 27

BRIGHTNESS  = [0.0, 0.03, 0.07, 0.12, 0.18, 0.25, 0.35, 0.47, 0.62, 0.78, 1.0]
DEFAULT_BRI = 10

CATEGORY_COLOR = {
    'VFR':  (0,   255, 0),
    'MVFR': (0,   0,   255),
    'IFR':  (255, 0,   0),
    'LIFR': (155, 0,   100),
}
WHITE = (55, 55, 55)

# Demo mode: 3 steps × 20 s, 4 airports each. wspd = wind_kt - 5 (matches metar_handler).
_DEMO_STEPS = [
    # Step 1: all categories, no wind
    [('VFR', 0),  ('MVFR', 0), ('IFR', 0),  ('LIFR', 0) ],
    # Step 2: all VFR, increasing wind (0 / 10kt / 20kt / 30kt)
    [('VFR', 0),  ('VFR',  5), ('VFR', 15), ('VFR',  25)],
    # Step 3: mixed categories and winds (15kt / no wind / 10kt / 25kt)
    [('VFR', 10), ('MVFR', 0), ('IFR', 5),  ('LIFR', 20)],
]
_DEMO_STEP_MS = 20_000


class LedHandler:

    def __init__(self):
        self.np        = neopixel.NeoPixel(machine.Pin(LED_PIN, machine.Pin.OUT), NUM_LEDS)
        self.board_led = neopixel.NeoPixel(machine.Pin(BOARD_LED_PIN, machine.Pin.OUT), 1)
        self.bri_index = config.data.get('bri_index', DEFAULT_BRI)
        print(f'[led] Brightness restored to level {self.bri_index} ({int(BRIGHTNESS[self.bri_index]*100)}%)')

    def _dim(self, rgb):
        b = BRIGHTNESS[self.bri_index]
        return (int(rgb[0] * b), int(rgb[1] * b), int(rgb[2] * b))

    def _set_all(self, rgb):
        c = self._dim(rgb)
        for i in range(NUM_LEDS):
            self.np[i] = c
        self.np.write()

    def _set_group(self, a_idx, rgb):
        c     = self._dim(rgb)
        start = a_idx * LEDS_PER_GROUP
        for i in range(LEDS_PER_GROUP):
            self.np[start + i] = c

    async def update_brightness(self, new_index, np_ctx):
        self.bri_index      = new_index
        np_ctx['bri_index'] = new_index
        config.update({'bri_index': new_index})
        mode = np_ctx.get('display_mode', 'weather')
        if mode == 'solid':
            rgb = np_ctx.get('display_color', WHITE)
        elif mode == 'pattern':
            rgb = (0, 0, 0)
        elif np_ctx.get('rloop', False):
            rgb = (200, 0, 0)
        else:
            airports = np_ctx.get('airports', [])
            apt = airports[0] if airports else {}
            if apt.get('wled', False):
                rgb = WHITE
            elif apt.get('base_color'):
                rgb = apt['base_color']
            else:
                rgb = (0, 0, 0)
        self._set_all(rgb)
        await asyncio.sleep_ms(10)

    @staticmethod
    def _hue_to_rgb(h):
        h = int(h * 255 / 360)
        h = max(0, min(255, h))
        if h < 85:
            return (255 - h * 3, h * 3, 0)
        elif h < 170:
            h -= 85
            return (0, 255 - h * 3, h * 3)
        else:
            h -= 170
            return (h * 3, 0, 255 - h * 3)

    async def run(self, np_ctx):
        XMAS           = [(255, 0, 0), (0, 0, 0), (0, 220, 0), (0, 0, 0)]
        FADE_WIDTH     = 1.0
        BOARD_DIM      = 0.06
        base_hue       = 0
        chase_starts   = [time.ticks_ms()] * NUM_AIRPORTS
        demo_step      = 0
        demo_step_t0   = time.ticks_ms()
        demo_chase_t0s = [time.ticks_ms()] * NUM_AIRPORTS

        while True:
            now  = time.ticks_ms()
            mode = np_ctx.get('display_mode', 'weather')

            # ── LED drawing ───────────────────────────────────────────────────
            blink_on = (now // 400) % 2 == 0

            if np_ctx.get('rloop', False):
                # WiFi lost: all 28 LEDs blink red
                self._set_all((200, 0, 0) if blink_on else (0, 0, 0))

            elif mode == 'pattern':
                ptype = np_ctx.get('pattern_type', 'rainbow_chase')
                if ptype == 'rainbow_chase':
                    for i in range(NUM_LEDS):
                        hue = (base_hue + i * (360 // NUM_LEDS)) % 360
                        self.np[i] = self._dim(self._hue_to_rgb(hue))
                    self.np.write()
                    base_hue = (base_hue + 1) % 360
                elif ptype == 'rainbow_fade':
                    hue = (now // 50) % 360
                    c = self._dim(self._hue_to_rgb(hue))
                    for i in range(NUM_LEDS):
                        self.np[i] = c
                    self.np.write()
                elif ptype == 'christmas':
                    pos = int(now // 700) % 4
                    for i in range(NUM_LEDS):
                        self.np[i] = self._dim(XMAS[(i + pos) % 4])
                    self.np.write()
                elif ptype == 'demo':
                    if time.ticks_diff(now, demo_step_t0) >= _DEMO_STEP_MS:
                        demo_step      = (demo_step + 1) % len(_DEMO_STEPS)
                        demo_step_t0   = now
                        demo_chase_t0s = [now] * NUM_AIRPORTS
                    step = _DEMO_STEPS[demo_step]
                    for a_idx in range(NUM_AIRPORTS):
                        cat, wspd = step[a_idx]
                        base_color = CATEGORY_COLOR[cat]
                        start = a_idx * LEDS_PER_GROUP
                        if wspd == 0:
                            self._set_group(a_idx, base_color)
                        else:
                            dim_color = tuple(int(c * 0.6) for c in base_color)
                            bright    = tuple(min(c + 100, 255) for c in base_color)
                            divisor   = 8000.0 * (4.0 / wspd)
                            elapsed   = time.ticks_diff(now, demo_chase_t0s[a_idx])
                            pos       = (elapsed / divisor) * LEDS_PER_GROUP
                            pw        = pos % LEDS_PER_GROUP
                            for i in range(LEDS_PER_GROUP):
                                sd = i - pw
                                if sd > LEDS_PER_GROUP / 2:  sd -= LEDS_PER_GROUP
                                elif sd < -LEDS_PER_GROUP / 2: sd += LEDS_PER_GROUP
                                d = abs(sd)
                                if d >= 2.0:
                                    pixel = base_color
                                elif sd > 0:
                                    if d < FADE_WIDTH:
                                        f = 1.0 - (d / FADE_WIDTH)
                                        pixel = tuple(int(dim_color[j] + f * (bright[j] - dim_color[j])) for j in range(3))
                                    else:
                                        t = (d - FADE_WIDTH) / (2.0 - FADE_WIDTH)
                                        pixel = tuple(int(dim_color[j] + t * (base_color[j] - dim_color[j])) for j in range(3))
                                else:
                                    if d < FADE_WIDTH:
                                        f = 1.0 - (d / FADE_WIDTH)
                                        pixel = tuple(int(base_color[j] + f * (bright[j] - base_color[j])) for j in range(3))
                                    else:
                                        pixel = base_color
                                self.np[start + i] = self._dim(pixel)
                    self.np.write()

            elif mode == 'solid':
                self._set_all(np_ctx.get('display_color', (255, 255, 255)))

            else:  # weather — per-airport groups
                airports = np_ctx.get('airports', [{}, {}, {}, {}])
                for a_idx in range(NUM_AIRPORTS):
                    apt   = airports[a_idx]
                    start = a_idx * LEDS_PER_GROUP

                    if apt.get('api_error', False):
                        c = WHITE if blink_on else (0, 0, 0)
                        self._set_group(a_idx, c)

                    elif apt.get('wcloop', False):
                        wspd       = max(apt.get('wspd', 10), 1)
                        base_color = apt.get('base_color', (0, 0, 200))
                        dim_color  = tuple(int(c * 0.6) for c in base_color)
                        bright     = tuple(min(c + 100, 255) for c in base_color)
                        divisor    = 8000.0 * (4.0 / wspd)
                        elapsed    = time.ticks_diff(now, chase_starts[a_idx])
                        pos        = (elapsed / divisor) * LEDS_PER_GROUP
                        pw = pos % LEDS_PER_GROUP
                        for i in range(LEDS_PER_GROUP):
                            sd = i - pw
                            if sd > LEDS_PER_GROUP / 2:  sd -= LEDS_PER_GROUP
                            elif sd < -LEDS_PER_GROUP / 2: sd += LEDS_PER_GROUP
                            d = abs(sd)
                            if d >= 2.0:
                                pixel = base_color
                            elif sd > 0:
                                if d < FADE_WIDTH:
                                    f = 1.0 - (d / FADE_WIDTH)
                                    pixel = tuple(int(dim_color[j] + f * (bright[j] - dim_color[j])) for j in range(3))
                                else:
                                    t = (d - FADE_WIDTH) / (2.0 - FADE_WIDTH)
                                    pixel = tuple(int(dim_color[j] + t * (base_color[j] - dim_color[j])) for j in range(3))
                            else:
                                if d < FADE_WIDTH:
                                    f = 1.0 - (d / FADE_WIDTH)
                                    pixel = tuple(int(base_color[j] + f * (bright[j] - base_color[j])) for j in range(3))
                                else:
                                    pixel = base_color
                            self.np[start + i] = self._dim(pixel)
                        # write happens after all groups are drawn

                    elif apt.get('wled', False):
                        self._set_group(a_idx, WHITE)

                    else:
                        self._set_group(a_idx, apt.get('base_color', (0, 0, 0)))

                self.np.write()

            # ── Onboard LED (mirrors airport 1 state) ─────────────────────────
            if np_ctx.get('rloop', False):
                board_rgb = (int(200 * BOARD_DIM), 0, 0) if blink_on else (0, 0, 0)
            else:
                airports = np_ctx.get('airports', [{}])
                apt0 = airports[0] if airports else {}
                if apt0.get('wled', False):
                    v = int(55 * BOARD_DIM)
                    board_rgb = (v, v, v)
                else:
                    rgb = apt0.get('base_color', (0, 0, 0))
                    board_rgb = (int(rgb[0] * BOARD_DIM), int(rgb[1] * BOARD_DIM), int(rgb[2] * BOARD_DIM))
            self.board_led[0] = board_rgb
            self.board_led.write()

            await asyncio.sleep_ms(20)
