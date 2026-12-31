// Nova's face: two rounded eyes that glide around, blink and change mood.
// They never sit still, so they are safe for the OLED over months.
//   happy    - ^ ^ (default). Blinks as a cheerful squint, hops now and then
//   neutral  - plain eyes, looking around
//   tired    - droopy outer lids (Safari mood button)
//   sleepy   - nearly shut + floating z (Safari mood button)
//   surprised- big round eyes (new mail just arrived)
//   love     - beating hearts (hold the pin while the eyes show = pet Nova)
//   angry    - slanted "determined" lids (focus session starts)

struct EyeState {
  float x, y, tx, ty, open, lift;
  unsigned long last, nextBlink, nextLook, blinkEnd, hopStart, nextHop;
} eye = {0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0};

// Moves `cur` smoothly toward `target`; tau = how slow (ms). Same speed at any frame rate.
float ease(float cur, float target, float dt, float tau) { return cur + (target - cur) * (1 - exp(-dt / tau)); }

void heart(int cx, int cy, int s) {
  oled.fillCircle(cx - s / 2, cy - s / 4, s / 2 + 1, W);
  oled.fillCircle(cx + s / 2, cy - s / 4, s / 2 + 1, W);
  oled.fillTriangle(cx - s - 1, cy - s / 8, cx + s + 1, cy - s / 8, cx, cy + s, W);
}

void drawEyesMood(Mood m) {
  unsigned long ms = millis();
  float dt = eye.last ? min(100UL, ms - eye.last) : 16;
  eye.last = ms;
  bool happy = m == M_HAPPY;

  if (ms > eye.nextLook) {  // glance somewhere new
    eye.tx = random(-14, 15);
    eye.ty = random(-6, 7);
    if (random(3) == 0) { eye.tx = 0; eye.ty = 0; }  // look back at you
    eye.nextLook = ms + random(1500, 4500);
  }
  if (ms > eye.nextBlink) {
    eye.blinkEnd = ms + (happy ? 280 : 150);
    eye.nextBlink = ms + random(2500, 6000);
    if (!happy && random(5) == 0) eye.nextBlink = ms + 380;  // sometimes a double blink
  }
  if (!eye.nextHop) eye.nextHop = ms + 4000;
  if (happy && ms > eye.nextHop) { eye.hopStart = ms; eye.nextHop = ms + random(7000, 15000); }
  bool blinking = ms < eye.blinkEnd;

  eye.x = ease(eye.x, eye.tx, dt, 150);
  eye.y = ease(eye.y, eye.ty, dt, 150);
  eye.open = ease(eye.open, happy ? 1.0 : blinking ? 0.05 : (m == M_SLEEPY ? 0.15 : 1.0), dt, 35);
  eye.lift = ease(eye.lift, happy && blinking ? 1.0 : 0.0, dt, 70);  // happy blink = squint
  float hop = 0;
  if (happy && eye.hopStart && ms - eye.hopStart < 450) hop = -5 * sin(PI * (ms - eye.hopStart) / 450.0);

  oled.clearDisplay();
  int cx = 64 + lround(eye.x), cy = 32 + lround(eye.y + hop);
  if (m == M_LOVE) {
    int s = 11 + lround(2 * sin(ms / 110.0));  // heartbeat
    heart(cx - 26, cy, s);
    heart(cx + 26, cy, s);
    return;
  }

  int w = 34, h = 34, r = 9, gap = 14;
  if (m == M_SURPRISED) { w = 38; h = 40; r = 15; }
  int eh = max(2, (int)lround(h * eye.open));
  int top = cy - eh / 2;
  int lx = cx - gap / 2 - w, rx = cx + gap / 2;
  oled.fillRoundRect(lx, top, w, eh, min(r, eh / 2), W);
  oled.fillRoundRect(rx, top, w, eh, min(r, eh / 2), W);

  if (happy) {  // lower lid pushed up into a smile: ^ ^  (rises further while squinting)
    int lid = top + eh + 8 - lround(eye.lift * 9);
    oled.fillCircle(lx + w / 2, lid, w / 2 + 12, B);
    oled.fillCircle(rx + w / 2, lid, w / 2 + 12, B);
  } else if (m == M_TIRED || m == M_SLEEPY) {  // outer corners droop
    oled.fillTriangle(lx - 1, top - 1, lx + w, top - 1, lx - 1, top + eh / 2, B);
    oled.fillTriangle(rx - 1, top - 1, rx + w + 1, top - 1, rx + w + 1, top + eh / 2, B);
  } else if (m == M_ANGRY) {  // inner corners down
    oled.fillTriangle(lx - 1, top - 1, lx + w + 1, top - 1, lx + w + 1, top + eh / 2, B);
    oled.fillTriangle(rx - 1, top - 1, rx + w, top - 1, rx - 1, top + eh / 2, B);
  }
  if (m == M_SLEEPY) {  // floating z
    int zy = 20 - (ms / 120) % 20;
    oled.setTextSize(1);
    oled.setCursor(rx + w - 2, zy); oled.print("z");
    oled.setCursor(rx + w + 4, zy - 8); oled.print("Z");
  }
}

void drawEyes() {
  drawEyesMood(currentMood());
}
