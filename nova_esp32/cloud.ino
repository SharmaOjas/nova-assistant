// Cloud Brain client + expressive micro-card OLED renderer (Phase 1).
// Polls Render FastAPI GET /api/display on Core 0 with X-Nova-Key and exponential backoff
// (15s -> 30s -> 60s -> 120s), while Core 1 keeps local Eyes smooth even during cold starts.

const unsigned long CLOUD_POLL_MS = 15000;
const unsigned long CLOUD_BACKOFF_MS[] = {15000, 30000, 60000, 120000};
const int CLOUD_BACKOFF_COUNT = 4;

CloudDisplay cloudState = {false, false, "eyes", M_HAPPY, "none", "", "", 10, 0, 0, 0};

Mood parseMood(const char* name) {
  if (!name) return M_HAPPY;
  for (int i = 0; i < M_COUNT; i++) {
    if (strcmp(name, MOOD_NAMES[i]) == 0) return (Mood)i;
  }
  return M_HAPPY;
}

void cloudTask(void*) {
  int backoffIdx = 0;
  unsigned long nextPollAt = 0;
  char lastHash[32] = "";
  WiFiClientSecure client;
  client.setInsecure();  // TLS transport to Render without bundling rotating root CAs
  HTTPClient http;
  http.setReuse(true);   // keep TLS session alive so long-poll updates arrive in ~0.3s
  const char* hdrKeys[] = {"X-Display-Hash"};
  http.collectHeaders(hdrKeys, 1);

  for (;;) {
    unsigned long now = millis();
    if ((long)(now - nextPollAt) < 0) {
      vTaskDelay(pdMS_TO_TICKS(50));
      continue;
    }

    if (!WiFi.isConnected() || !strlen(CLOUD_URL)) {
      http.end();
      client.stop();
      lastHash[0] = 0;
      xSemaphoreTake(lock, portMAX_DELAY);
      cloudState.online = false;
      xSemaphoreGive(lock);
      nextPollAt = millis() + CLOUD_BACKOFF_MS[backoffIdx];
      backoffIdx = min(backoffIdx + 1, CLOUD_BACKOFF_COUNT - 1);
      continue;
    }

    bool canLongPoll = lastHash[0] != 0 && cloudState.online;
    char url[192];
    if (canLongPoll) {
      snprintf(url, sizeof(url), "%s?wait=12&since=%s", CLOUD_URL, lastHash);
    } else {
      strlcpy(url, CLOUD_URL, sizeof(url));
    }

    int code = -1;
    String body;
    http.setConnectTimeout(4500);
    http.setTimeout(canLongPoll ? 16000 : 4500);
    if (http.begin(client, url)) {
      if (strlen(NOVA_API_KEY)) http.addHeader("X-Nova-Key", NOVA_API_KEY);
      code = http.GET();
      if (code == 200) {
        body = http.getString();
        String h = http.header("X-Display-Hash");
        if (h.length()) strlcpy(lastHash, h.c_str(), sizeof(lastHash));
      }
      if (code < 0) {
        http.end();
        client.stop();
        lastHash[0] = 0;
        // If a kept-alive TLS socket was closed by Render, retry once immediately on a fresh socket
        if (canLongPoll) {
          http.setTimeout(4500);
          if (http.begin(client, CLOUD_URL)) {
            if (strlen(NOVA_API_KEY)) http.addHeader("X-Nova-Key", NOVA_API_KEY);
            code = http.GET();
            if (code == 200) {
              body = http.getString();
              String h = http.header("X-Display-Hash");
              if (h.length()) strlcpy(lastHash, h.c_str(), sizeof(lastHash));
            }
          }
        }
      }
    }
    if (code != 200) {
      http.end();
      client.stop();
      lastHash[0] = 0;
    }

    if (code == 200 && body.length()) {
      JsonDocument doc;
      if (!deserializeJson(doc, body)) {
        const char* mode = doc["mode"] | "eyes";
        Mood mood = parseMood(doc["mood"] | "happy");
        const char* icon = doc["icon"] | "none";
        const char* title = doc["title"] | "";
        const char* sub = doc["subtitle"] | "";
        int prio = doc["priority"] | 10;
        long ttlSec = doc["ttl_seconds"] | 60;

        xSemaphoreTake(lock, portMAX_DELAY);
        bool changedAlert = (strcmp(mode, "alert") == 0 || prio >= 80) &&
                            (strcmp(cloudState.title, title) != 0 || strcmp(cloudState.subtitle, sub) != 0);
        cloudState.hasCloud = true;
        cloudState.online = true;
        strlcpy(cloudState.mode, mode, sizeof(cloudState.mode));
        cloudState.mood = mood;
        strlcpy(cloudState.icon, icon, sizeof(cloudState.icon));
        strlcpy(cloudState.title, title, sizeof(cloudState.title));
        strlcpy(cloudState.subtitle, sub, sizeof(cloudState.subtitle));
        cloudState.priority = prio;
        cloudState.ttlMs = ttlSec > 0 ? (unsigned long)ttlSec * 1000UL : 0;
        cloudState.fetchedAt = millis();
        if (changedAlert) cloudState.arrivedAt = cloudState.fetchedAt;
        xSemaphoreGive(lock);

        backoffIdx = 0;
        // Re-arm long-poll right away when server returned X-Display-Hash; else fall back to 15s poll
        nextPollAt = millis() + (lastHash[0] ? 80UL : CLOUD_POLL_MS);
        continue;
      }
    }

    // Failure / cold-start wakeup: exponential backoff 15s -> 30s -> 60s -> 2m
    xSemaphoreTake(lock, portMAX_DELAY);
    cloudState.online = false;
    xSemaphoreGive(lock);
    nextPollAt = millis() + CLOUD_BACKOFF_MS[backoffIdx];
    backoffIdx = min(backoffIdx + 1, CLOUD_BACKOFF_COUNT - 1);
  }
}

void drawCloudIcon(const char* icon, int cx, int cy) {
  if (strcmp(icon, "calendar") == 0 || strcmp(icon, "plan") == 0) {
    oled.drawRoundRect(cx - 10, cy - 9, 20, 18, 2, W);
    oled.fillRect(cx - 10, cy - 9, 20, 5, W);
    oled.fillRect(cx - 6, cy - 11, 2, 3, W);
    oled.fillRect(cx + 4, cy - 11, 2, 3, W);
    for (int dx = -5; dx <= 5; dx += 5) {
      oled.fillRect(cx + dx - 1, cy, 2, 2, W);
      oled.fillRect(cx + dx - 1, cy + 4, 2, 2, W);
    }
  } else if (strcmp(icon, "check") == 0) {
    oled.drawRoundRect(cx - 10, cy - 10, 20, 20, 4, W);
    oled.drawLine(cx - 5, cy, cx - 1, cy + 4, W);
    oled.drawLine(cx - 1, cy + 4, cx + 6, cy - 4, W);
    oled.drawLine(cx - 5, cy + 1, cx - 1, cy + 5, W);
    oled.drawLine(cx - 1, cy + 5, cx + 6, cy - 3, W);
  } else if (strcmp(icon, "mail_urgent") == 0 || strcmp(icon, "mail") == 0 || strcmp(icon, "drafts") == 0) {
    oled.drawRect(cx - 11, cy - 7, 22, 15, W);
    oled.drawLine(cx - 11, cy - 7, cx, cy + 1, W);
    oled.drawLine(cx + 10, cy - 7, cx, cy + 1, W);
    if (strcmp(icon, "mail_urgent") == 0) {
      oled.fillCircle(cx + 10, cy - 7, 4, W);
      oled.drawFastVLine(cx + 10, cy - 9, 3, B);
      oled.drawPixel(cx + 10, cy - 5, B);
    }
  } else if (strcmp(icon, "timer") == 0 || strcmp(icon, "pause") == 0) {
    oled.drawCircle(cx, cy, 10, W);
    if (strcmp(icon, "pause") == 0) {
      oled.fillRect(cx - 4, cy - 4, 3, 8, W);
      oled.fillRect(cx + 1, cy - 4, 3, 8, W);
    } else {
      oled.drawLine(cx, cy, cx, cy - 6, W);
      oled.drawLine(cx, cy, cx + 5, cy + 2, W);
    }
  } else if (strcmp(icon, "moon") == 0) {
    oled.fillCircle(cx - 1, cy, 9, W);
    oled.fillCircle(cx + 4, cy - 2, 8, B);
  } else if (strcmp(icon, "rain") == 0 || strcmp(icon, "weather") == 0) {
    oled.fillCircle(cx - 4, cy - 2, 5, W);
    oled.fillCircle(cx + 3, cy - 4, 6, W);
    oled.fillRect(cx - 5, cy - 2, 11, 5, W);
    oled.drawLine(cx - 4, cy + 5, cx - 6, cy + 9, W);
    oled.drawLine(cx, cy + 5, cx - 2, cy + 9, W);
    oled.drawLine(cx + 4, cy + 5, cx + 2, cy + 9, W);
  } else if (strcmp(icon, "stock") == 0) {
    oled.drawLine(cx - 10, cy + 6, cx - 3, cy + 1, W);
    oled.drawLine(cx - 3, cy + 1, cx + 2, cy + 4, W);
    oled.drawLine(cx + 2, cy + 4, cx + 10, cy - 6, W);
    oled.drawLine(cx + 5, cy - 6, cx + 10, cy - 6, W);
    oled.drawLine(cx + 10, cy - 6, cx + 10, cy - 1, W);
  } else if (strcmp(icon, "plane") == 0) {
    oled.drawLine(cx - 10, cy, cx + 10, cy, W);
    oled.drawLine(cx - 2, cy, cx + 3, cy - 8, W);
    oled.drawLine(cx - 2, cy, cx + 3, cy + 8, W);
    oled.drawLine(cx - 9, cy, cx - 11, cy - 4, W);
  } else if (strcmp(icon, "msg") == 0) {
    oled.drawRoundRect(cx - 11, cy - 8, 22, 14, 3, W);
    oled.drawTriangle(cx - 4, cy + 6, cx + 2, cy + 6, cx - 6, cy + 11, W);
  } else {
    // bell / alert
    oled.drawTriangle(cx, cy - 10, cx - 10, cy + 8, cx + 10, cy + 8, W);
    oled.drawFastVLine(cx, cy - 4, 7, W);
    oled.drawPixel(cx, cy + 5, W);
  }
}

void drawCompactFocusEyes(const CloudDisplay& d) {
  oled.clearDisplay();
  unsigned long ms = millis();
  int cx = 64 + ox;
  int cy = 19 + oy;
  int w = 24, h = 22, r = 6, gap = 12;
  int lx = cx - gap / 2 - w, rx = cx + gap / 2;
  oled.fillRoundRect(lx, cy - h / 2, w, h, r, W);
  oled.fillRoundRect(rx, cy - h / 2, w, h, r, W);
  if (d.mood == M_ANGRY) {
    oled.fillTriangle(lx - 1, cy - h / 2 - 1, lx + w + 1, cy - h / 2 - 1, lx + w + 1, cy - 1, B);
    oled.fillTriangle(rx - 1, cy - h / 2 - 1, rx + w + 1, cy - h / 2 - 1, rx - 1, cy - 1, B);
  } else if (d.mood == M_HAPPY) {
    int lid = cy + h / 2 + 5;
    oled.fillCircle(lx + w / 2, lid, w / 2 + 8, B);
    oled.fillCircle(rx + w / 2, lid, w / 2 + 8, B);
  }

  oled.drawFastHLine(12 + ox, 39 + oy, 104, W);
  char line1[24];
  if (d.ttlMs > 0 && (strstr(d.title, "FOCUS") || strstr(d.title, "BREAK"))) {
    long elapsed = (long)((ms - d.fetchedAt) / 1000UL);
    long rem = max(0L, (long)(d.ttlMs / 1000UL) - elapsed);
    const char* tag = strstr(d.title, "BREAK") ? "BREAK" : "FOCUS";
    snprintf(line1, sizeof(line1), "%02ld:%02ld %s", rem / 60, rem % 60, tag);
  } else {
    strlcpy(line1, d.title, sizeof(line1));
  }
  centerText(line1, 44, 1);
  if (d.subtitle[0]) centerText(d.subtitle, 54, 1);
}

void drawMicroCard(const CloudDisplay& d) {
  oled.clearDisplay();
  bool isAlert = (strcmp(d.mode, "alert") == 0 || d.priority >= 80);
  bool flash = isAlert && (millis() - d.arrivedAt < 1200) && ((millis() / 200) % 2);
  oled.invertDisplay(flash);

  // 1. Desk Clock: big readable time + date
  if (strcmp(d.mode, "clock") == 0 && d.title[0]) {
    char tBuf[24];
    strlcpy(tBuf, d.title, sizeof(tBuf));
    char* sp = strchr(tBuf, ' ');
    char ampm[6] = "";
    if (sp) {
      *sp = '\0';
      strlcpy(ampm, sp + 1, sizeof(ampm));
    }
    int len = strlen(tBuf);
    int tx = max(2, (128 - len * 18 - (ampm[0] ? 18 : 0)) / 2) + ox;
    oled.setTextColor(W);
    oled.setTextSize(3);
    oled.setCursor(tx, 10 + oy);
    oled.print(tBuf);
    if (ampm[0]) {
      oled.setTextSize(1);
      oled.setCursor(tx + len * 18 + 4, 24 + oy);
      oled.print(ampm);
    }
    oled.drawFastHLine(12 + ox, 41 + oy, 104, W);
    if (d.subtitle[0]) centerText(d.subtitle, 49, 1);
    return;
  }

  // 2. Weather: cloud/moon icon + big temperature + details
  if (strcmp(d.mode, "weather") == 0 && isdigit((unsigned char)d.title[0])) {
    drawCloudIcon(d.icon, 26 + ox, 22 + oy);
    char tBuf[24];
    strlcpy(tBuf, d.title, sizeof(tBuf));
    char* sp = strchr(tBuf, ' ');
    char cond[20] = "";
    if (sp) {
      *sp = '\0';
      strlcpy(cond, sp + 1, sizeof(cond));
    }
    oled.setTextColor(W);
    oled.setTextSize(3);
    oled.setCursor(52 + ox, 10 + oy);
    oled.print(tBuf);
    oled.drawFastHLine(10 + ox, 40 + oy, 108, W);
    if (cond[0]) centerText(cond, 44, 1);
    if (d.subtitle[0]) centerText(d.subtitle, 54, 1);
    return;
  }

  // 3. Stocks: plain-English AI headline or ticker insight (minimal number overload)
  if (strcmp(d.mode, "stocks") == 0 && d.title[0]) {
    oled.setTextColor(W);
    int len = strlen(d.title);
    if (len <= 10) {
      centerText(d.title, 14, 2);
    } else {
      drawCloudIcon("stock", 64 + ox, 14 + oy);
      centerText(d.title, 28, 1);
    }
    oled.drawFastHLine(10 + ox, 40 + oy, 108, W);
    if (d.subtitle[0]) centerText(d.subtitle, 48, 1);
    return;
  }

  // 4. Radar: CSMIA crossed runways (09/27 & 14/32) + Home + approaching aircraft vectors
  if (strcmp(d.mode, "radar") == 0 && strncmp(d.icon, "rmap:", 5) == 0) {
    int hx = 58, hy = 12, r9x = 54, r9y = 28, r27x = 70, r27y = 28, r14x = 60, r14y = 24, r32x = 68, r32y = 32;
    if (sscanf(d.icon + 5, "%d,%d,%d,%d,%d,%d,%d,%d,%d,%d",
               &hx, &hy, &r9x, &r9y, &r27x, &r27y, &r14x, &r14y, &r32x, &r32y) >= 10) {
      // Extended final-approach dotted lines along RWY 09/27
      int dx = r27x - r9x, dy = r27y - r9y;
      for (int s = 1; s <= 5; s++) {
        oled.drawPixel(r9x - dx * s + ox, r9y - dy * s + oy, W);
        oled.drawPixel(r27x + dx * s + ox, r27y + dy * s + oy, W);
      }
      // Crossed Mumbai runways (bold 2px lines)
      oled.drawLine(r9x + ox, r9y + oy, r27x + ox, r27y + oy, W);
      oled.drawLine(r9x + ox, r9y + 1 + oy, r27x + ox, r27y + 1 + oy, W);
      oled.drawLine(r14x + ox, r14y + oy, r32x + ox, r32y + oy, W);
      oled.drawLine(r14x + 1 + ox, r14y + oy, r32x + 1 + ox, r32y + oy, W);

      // Home marker (tiny house square + blinking pixel)
      oled.drawRect(hx - 2 + ox, hy - 2 + oy, 5, 5, W);
      if ((millis() / 450) % 2) oled.drawPixel(hx + ox, hy + oy, W);

      // Parse live aircraft blips after '|'
      const char* bar = strchr(d.icon, '|');
      if (bar && *(bar + 1)) {
        const char* cur = bar + 1;
        int idxP = 0;
        while (cur && *cur && idxP < 4) {
          int px = 0, py = 0, hdg = 0;
          if (sscanf(cur, "%d,%d,%d", &px, &py, &hdg) >= 2) {
            float rad = hdg * 3.1415926f / 180.0f;
            int nx = (int)roundf(sinf(rad) * 5.0f);
            int ny = (int)roundf(-cosf(rad) * 5.0f);
            if (idxP == 0) {
              oled.fillCircle(px + ox, py + oy, 2, W);
              if ((millis() / 350) % 2) oled.drawCircle(px + ox, py + oy, 4, W);
            } else {
              oled.fillCircle(px + ox, py + oy, 1, W);
            }
            oled.drawLine(px + ox, py + oy, px + nx + ox, py + ny + oy, W);
            idxP++;
          }
          cur = strchr(cur, ';');
          if (cur) cur++;
        }
      }
      oled.drawFastHLine(0, 46, 128, W);
      oled.setTextColor(W);
      if (d.title[0]) centerText(d.title, 48, 1);
      if (d.subtitle[0]) centerText(d.subtitle, 56, 1);
      return;
    }
  }

  // 4. Default compact card (alerts, plan, mail, radar, message)
  drawCloudIcon(d.icon, 64 + ox, 19 + oy);
  oled.drawFastHLine(12 + ox, 39 + oy, 104, W);
  oled.setTextSize(1);
  if (d.title[0]) centerText(d.title, 44, 1);
  if (d.subtitle[0]) centerText(d.subtitle, 54, 1);
}

void renderCloudDisplay() {
  CloudDisplay d;
  xSemaphoreTake(lock, portMAX_DELAY);
  d = cloudState;
  xSemaphoreGive(lock);

  bool offline = !d.hasCloud || !d.online;
  bool alertExpired = (strcmp(d.mode, "alert") == 0 || d.priority >= 80) &&
                      d.ttlMs > 0 && (millis() - d.fetchedAt >= d.ttlMs);

  // Subtle brightness dimming when sleepy at night
  uint8_t wantBright = (offline && isNight()) || (!offline && d.mood == M_SLEEPY)
                         ? min(cfg.bright, 24)
                         : cfg.bright;
  static int lastAppliedBright = -1;
  if (wantBright != lastAppliedBright) {
    lastAppliedBright = wantBright;
    oled.ssd1306_command(SSD1306_SETCONTRAST);
    oled.ssd1306_command(wantBright);
  }

  if (offline || alertExpired) {
    oled.invertDisplay(false);
    drawEyesMood(isNight() ? M_SLEEPY : M_HAPPY);
    if (offline && ((millis() / 600) % 2)) {
      oled.drawCircle(123 + ox, 4 + oy, 2, W);  // subtle waking/offline indicator
    }
  } else if (strcmp(d.mode, "eyes") == 0) {
    oled.invertDisplay(false);
    drawEyesMood(d.mood);
  } else if (strcmp(d.mode, "focus") == 0) {
    oled.invertDisplay(false);
    if (!d.title[0]) drawEyesMood(d.mood);
    else drawCompactFocusEyes(d);
  } else {
    drawMicroCard(d);
  }

  oled.display();
}
