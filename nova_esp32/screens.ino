// Mail, clock, calendar, focus, message and alert pages.
// Text goes through at(), which adds the 1px burn-in shift.

void at(int x, int y) { oled.setCursor(x + ox, y + oy); }

void centerText(const String& s, int y, int size) {
  oled.setTextSize(size);
  at((128 - (int)s.length() * 6 * size) / 2, y);
  oled.print(s);
}

void rightText(const String& s, int y) { at(128 - 6 * s.length(), y); oled.print(s); }

// Word-wraps text into 21-character lines and shows `rows` of them from y. Longer text scrolls
// up one line every 1.5 s (after 2 s to start reading), waits 3 s at the end, then starts over.
void scrollText(const String& s, int y, int rows, unsigned long since) {
  uint16_t ls[30];
  uint8_t ll[30];
  int n = 0, i = 0, len = s.length();
  while (i < len && n < 30) {
    while (i < len && s[i] == ' ') i++;
    if (i >= len) break;
    int end = min(i + 21, len), nl = s.indexOf('\n', i);
    if (nl >= 0 && nl < end) { ls[n] = i; ll[n++] = nl - i; i = nl + 1; continue; }  // line break
    if (end < len && s[end] != ' ' && s[end] != '\n') {  // don't cut a word in half
      int sp = s.lastIndexOf(' ', end);
      if (sp > i) end = sp;
    }
    ls[n] = i; ll[n++] = end - i;
    i = end;
  }
  int off = 0, extra = n - rows;
  if (extra > 0) {
    long t = (long)((millis() - since) % (2000UL + extra * 1500UL + 3000UL)) - 2000;
    off = t < 0 ? 0 : min((int)(t / 1500), extra);
    int barH = max(4, rows * 8 * rows / n), barY = y + (rows * 8 - barH) * off / extra;
    oled.drawFastVLine(127 + ox, barY + oy, barH, W);  // scroll bar
  }
  for (int r = 0; r < rows && off + r < n; r++) {
    at(0, y + r * 8);
    oled.write((const uint8_t*)(s.c_str() + ls[off + r]), ll[off + r]);
  }
}

String hhmm(time_t t) {  // 1:05pm
  struct tm tm;
  localtime_r(&t, &tm);
  int h = tm.tm_hour % 12;
  char b[10];
  snprintf(b, sizeof b, "%d:%02d%s", h ? h : 12, tm.tm_min, tm.tm_hour < 12 ? "am" : "pm");
  return b;
}

String untilText(long sec) {  // 25m, 2h05m
  long m = (sec + 59) / 60;
  if (m < 60) return String(m) + "m";
  char b[12];
  snprintf(b, sizeof b, "%ldh%02ldm", m / 60, m % 60);
  return b;
}

void drawMail() {  // one page per account: AI summary, then each important mail (tap for the next)
  xSemaphoreTake(lock, portMAX_DELAY);
  AcctMail m = acctMail[mailIdx];
  xSemaphoreGive(lock);
  oled.clearDisplay();
  oled.setTextSize(1);
  envelope(ox, oy + 1, W);
  at(11, 0); oled.print(ACCOUNTS[mailIdx].label);
  int pages = m.hasAi && m.today ? 1 + m.aiItems : 1, p = min(subIdx, pages - 1);
  rightText(pages > 1 ? String(p + 1) + "/" + pages : String(m.today) + " today", 0);
  oled.drawFastHLine(ox, 10 + oy, 127, W);
  if (!m.today) {
    centerText("No unread mail", 24, 1);
    centerText("today :)", 36, 1);
  } else if (m.hasAi && !p) {
    scrollText(m.aiSum, 14, 4, subAt);
    at(0, 48); oled.print(m.aiN ? String(m.aiN) + " important" : String("Nothing important"));
    at(0, 56); oled.print(String(m.today) + " unread" + (m.aiN ? ", tap" : ""));
  } else if (m.hasAi) {
    at(0, 14); oled.print("! "); oled.print(m.aiWho[p - 1]);
    scrollText(m.aiGist[p - 1], 24, 5, subAt);
  } else {
    at(0, 14); oled.print(m.from);
    scrollText(m.subj, 24, 5, subAt);
  }
}

void drawClock() {
  oled.clearDisplay();
  struct tm t;
  if (!localNow(t)) { centerText("Syncing time...", 28, 1); return; }
  char b[16];
  oled.setTextSize(1);
  strftime(b, sizeof b, "%a %d %b", &t);
  at(0, 0); oled.print(b);
  if (unread) {
    String s(unread);
    envelope(128 - 6 * s.length() - 10 + ox, oy + 1, W);
    rightText(s, 0);
  }
  int h = t.tm_hour % 12;
  snprintf(b, sizeof b, "%2d%c%02d", h ? h : 12, t.tm_sec % 2 ? ' ' : ':', t.tm_min);
  oled.setTextSize(3);
  at(8, 16); oled.print(b);  // 5 chars x 18px
  oled.setTextSize(1);
  at(102, 17); oled.print(t.tm_hour < 12 ? "AM" : "PM");
  snprintf(b, sizeof b, ":%02d", t.tm_sec);
  at(102, 31); oled.print(b);
  CalEvent e = copyEvent();
  String next = !e.has ? "No upcoming events"
              : (time(nullptr) >= (time_t)e.start ? "Now " : hhmm(e.start) + " ") + e.title;
  at(0, 52); oled.print(next.substring(0, 21));
}

void drawCalendar() {
  oled.clearDisplay();
  oled.setTextSize(1);
  CalEvent e = copyEvent();
  time_t n = time(nullptr);
  at(0, 0); oled.print("NEXT UP");
  oled.drawFastHLine(ox, 10 + oy, 127, W);
  if (!e.has) {
    centerText("Nothing planned", 24, 1);
    centerText("for the next 24h", 36, 1);
    return;
  }
  rightText(n >= (time_t)e.start ? "NOW" : "in " + untilText(e.start - n), 0);
  String title = e.title;
  oled.setTextSize(title.length() <= 10 ? 2 : 1);
  at(0, 16); oled.print(title);
  oled.setTextSize(1);
  at(0, 56); oled.print(hhmm(e.start) + " - " + hhmm(e.end));
}

void drawFocus() {
  oled.clearDisplay();
  oled.setTextSize(1);
  String label = phase == F_IDLE ? "READY" : paused ? "PAUSED" : phase == F_FOCUS ? "FOCUS" : "BREAK";
  String task = phase == F_BREAK ? "Break time" : focusTask.length() ? focusTask : "Focus";
  at(0, 0); oled.print(task.substring(0, 20 - label.length()));
  rightText(label, 0);

  unsigned long left = phase == F_IDLE ? cfg.focusMin * 60UL : (phaseLeft() + 999) / 1000;
  char b[10];
  snprintf(b, sizeof b, "%02lu:%02lu", left / 60, left % 60);
  if (!(paused && (millis() / 500) % 2)) centerText(b, 16, 3);  // blinks when paused
  oled.setTextSize(1);

  if (phase != F_IDLE) {  // progress bar
    oled.drawRect(ox, 44 + oy, 126, 6, W);
    oled.fillRect(ox + 1, 45 + oy, (int)(124 * (1.0 - (float)phaseLeft() / phaseLen)), 4, W);
  }
  at(0, 56); oled.print("Today " + String(todayFocusMin) + "m");
  if (phase == F_IDLE) rightText("hold=start", 56);
  else if (held.has) { String s(held.count); envelope(128 - 6 * s.length() - 10 + ox, 57 + oy, W); rightText(s, 56); }
  else rightText(paused ? "hold=go" : "hold=pause", 56);
}

void drawPhone() {  // iPhone: AI summary, then every notification, newest first (tap for the next)
  xSemaphoreTake(lock, portMAX_DELAY);
  int n = notifN, p = min(subIdx, notifN);
  Notif x = p ? notifs[p - 1] : Notif{};
  String sum = notifSum;
  int batt = phoneBattery;
  xSemaphoreGive(lock);
  oled.clearDisplay();
  oled.setTextSize(1);
  oled.drawFastHLine(ox, 10 + oy, 127, W);
  if (p) {  // one notification
    at(0, 1); oled.print(x.app);
    long ago = (long)time(nullptr) - (long)x.t;
    rightText((ago < 60 ? String("now") : untilText(ago)) + " " + p + "/" + n, 1);
    at(0, 14); oled.print(String(x.title).substring(0, 21));
    scrollText(x.msg, 24, 5, subAt);
    return;
  }
  oled.drawRoundRect(ox, oy, 6, 9, 1, W);  // little phone
  at(9, 1); oled.print("iPhone");
  rightText(!phoneLinked ? String("not linked") : batt >= 0 ? String(batt) + "%" : String("linked"), 1);
  if (!phoneLinked) {
    at(0, 14); oled.print("Pair once: iPhone");
    at(0, 24); oled.print("Settings > Bluetooth");
    at(0, 34); oled.print("> Nova > Pair, then");
    at(0, 44); oled.print("Allow notifications");
    return;
  }
  if (!n) { centerText("No notifications", 28, 1); return; }
  scrollText(sum.length() ? sum : String("Hold to summarize with AI"), 14, 4, subAt);
  at(0, 56); oled.print(String(n) + " recent, tap to read");
}

void drawMusic() {  // what the iPhone is playing; hold = play/pause
  xSemaphoreTake(lock, portMAX_DELAY);
  Music m = music;
  xSemaphoreGive(lock);
  oled.clearDisplay();
  oled.setTextSize(1);
  oled.fillCircle(2 + ox, 7 + oy, 2, W);  // note
  oled.drawFastVLine(4 + ox, oy, 7, W);
  at(9, 1); oled.print("Now playing");
  rightText(m.playing ? ">" : "||", 1);
  oled.drawFastHLine(ox, 10 + oy, 127, W);
  scrollText(m.title, 14, 2, subAt);
  at(0, 32); oled.print(String(m.artist).substring(0, 21));
  for (int i = 0; i < 16; i++) {  // equalizer bars, still when paused
    int h = m.playing ? 2 + (int)(5 + 5 * sin(millis() / 140.0 + i * 1.7) * sin(millis() / 330.0 + i)) : 2;
    oled.fillRect(i * 8 + 1 + ox, 63 - h, 5, h, W);
  }
}

void drawCall() {  // incoming call: ringing phone, caller, what the sensor does
  xSemaphoreTake(lock, portMAX_DELAY);
  String who = call.who;
  xSemaphoreGive(lock);
  oled.clearDisplay();
  unsigned long t = millis();
  int x = 18, y = 22, shake = (t / 60) % 2 && (t % 1500) < 600 ? 1 : 0;  // buzzes in bursts
  oled.fillRoundRect(x - 5 + shake, y - 9, 10, 18, 2, W);  // handset
  oled.fillRect(x - 3 + shake, y - 6, 6, 11, B);
  for (int r = 0; r < 3; r++)  // waves moving out
    if ((t / 300) % 3 >= (unsigned)r) oled.drawCircle(x, y, 13 + r * 5, W);
  oled.fillRect(0, 0, 3, 64, B);
  oled.setTextSize(1);
  at(48, 6); oled.print("Calling...");
  if (who.length() <= 6) { oled.setTextSize(2); at(48, 18); }
  else { at(48, 20); }
  oled.print(who.substring(0, who.length() <= 6 ? 6 : 26));
  oled.setTextSize(1);
  oled.drawFastHLine(0, 44, 128, W);
  at(0, 48); oled.print("Tap: decline");
  at(0, 56); oled.print("Hold: answer");
}

void drawMessage() {
  oled.clearDisplay();
  oled.setTextSize(message.length() <= 40 ? 2 : 1);
  at(0, 0);
  oled.print(message);
}

void drawAlert() {  // pop-up: mail, calendar reminder, focus done...
  unsigned long t = millis() - alert.start;
  oled.invertDisplay(t < 1500 && (t / 250) % 2);  // flash 3 times when it arrives
  oled.clearDisplay();
  oled.setTextSize(1);
  oled.fillRect(0, 0, 128, 11, W);
  oled.setTextColor(B);
  int x = 2;
  if (alert.mail) { envelope(2, 2, B); x = 14; }
  oled.setCursor(x, 2); oled.print(alert.head);
  if (alert.tag.length()) { oled.setCursor(126 - 6 * alert.tag.length(), 2); oled.print(alert.tag); }
  oled.setTextColor(W);
  oled.setCursor(0, 14); oled.print(alert.line);
  oled.drawFastHLine(0, 24, 128, W);
  scrollText(alert.body, 28, 4, alert.start);
}
