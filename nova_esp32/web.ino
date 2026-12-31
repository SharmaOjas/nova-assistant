#if ENABLE_LOCAL_WEB
// Safari app: GET / serves the page (web_page.h), which talks to these JSON endpoints.

void sendState() {
  JsonDocument d;
  struct tm t;
  char b[8] = "--:--";
  if (localNow(t)) strftime(b, sizeof b, "%H:%M", &t);
  d["time"] = b;
  d["screen"] = SCREEN_NAMES[screen];
  d["showing"] = alert.on ? "alert" : !displayOn ? "off" : SCREEN_NAMES[shown];
  d["night"] = isNight();
  d["mood"] = MOOD_NAMES[currentMood()];
  d["msg"] = message;
  d["touch"] = touched();
  d["taps"] = tapCount;
  d["touchVal"] = touchVal;
  d["touchBase"] = (int)touchBase;
  d["zoom"] = zoom ? "wide" : "close";
  d["ip"] = WiFi.localIP().toString();

  JsonObject f = d["focus"].to<JsonObject>();
  f["phase"] = phase == F_IDLE ? "idle" : phase == F_FOCUS ? "focus" : "break";
  f["paused"] = paused;
  f["left"] = phaseLeft() / 1000;
  f["len"] = phaseLen / 1000;
  f["task"] = focusTask;
  f["today"] = todayFocusMin;
  f["sessions"] = sessions;
  f["held"] = held.has ? held.count : 0;

  CalEvent e = copyEvent();
  if (e.has) {
    JsonObject o = d["ev"].to<JsonObject>();
    o["title"] = e.title;
    o["when"] = hhmm(e.start) + " - " + hhmm(e.end);
    o["in"] = (long)e.start - (long)time(nullptr);
  }

  xSemaphoreTake(lock, portMAX_DELAY);
  d["unread"] = unread;
  JsonArray mail = d["mail"].to<JsonArray>();
  for (int i = 0; i < NUM_ACCOUNTS; i++) {
    JsonObject m = mail.add<JsonObject>();
    m["label"] = ACCOUNTS[i].label;
    m["today"] = acctMail[i].today;
    if (acctMail[i].hasAi) {
      m["sum"] = acctMail[i].aiSum;
      JsonArray imp = m["imp"].to<JsonArray>();
      for (int k = 0; k < acctMail[i].aiItems; k++)
        imp.add(String(acctMail[i].aiWho[k]) + ": " + acctMail[i].aiGist[k]);
    }
  }
  JsonObject ph = d["phone"].to<JsonObject>();
  ph["linked"] = phoneLinked;
  ph["sum"] = notifSum;
  if (call.ringing) ph["call"] = call.who;
  if (phoneBattery >= 0) ph["battery"] = phoneBattery;
  if (music.title[0]) { ph["song"] = music.title; ph["artist"] = music.artist; ph["playing"] = music.playing; }
  JsonArray nl = ph["list"].to<JsonArray>();
  for (int i = 0; i < min(notifN, 5); i++)
    nl.add(String(notifs[i].app) + ": " + notifs[i].title + " - " + notifs[i].msg);
  JsonArray ps = d["planes"].to<JsonArray>();
  for (int i = 0; i < planeCount; i++) {
    JsonObject p = ps.add<JsonObject>();
    p["flight"] = planes[i].flightNo;
    p["route"] = planes[i].route;
    p["alt"] = planes[i].alt;
    p["km"] = round(planes[i].km * 10) / 10;
    p["type"] = planes[i].type;
    p["trend"] = planes[i].rate < -300 ? "landing" : planes[i].rate > 300 ? "climbing" : "";
    p["sel"] = i == sel;
  }
  xSemaphoreGive(lock);

  JsonObject s = d["set"].to<JsonObject>();
  s["idle"] = cfg.idleMin;
  s["rotate"] = cfg.rotateSec;
  s["bright"] = cfg.bright;
  s["night"] = cfg.night ? 1 : 0;
  s["ns"] = cfg.nightStart;
  s["ne"] = cfg.nightEnd;
  s["fmin"] = cfg.focusMin;
  s["bmin"] = cfg.breakMin;

  String out;
  serializeJson(d, out);
  server.send(200, "application/json", out);
}

void handleDo() {  // buttons in the Safari app
  activity();
  for (int i = 0; i < S_COUNT; i++)
    if (server.arg("screen") == SCREEN_NAMES[i]) { closeAlert(); setScreen((Screen)i); }
  if (server.hasArg("msg")) {
    message = server.arg("msg");
    message.trim();
    setScreen(message.length() ? S_MESSAGE : S_CLOCK);
  }
  if (server.hasArg("summarize")) notifSumNow = true;  // Gemini summary of iPhone notifications
  String mu = server.arg("music");
  if (mu == "toggle") musicCmd = 2; else if (mu == "next") musicCmd = 3; else if (mu == "prev") musicCmd = 4;
  String f = server.arg("focus");
  if (f == "start") focusStart(server.hasArg("min") ? constrain(server.arg("min").toInt(), 1, 180) : cfg.focusMin, server.arg("task").substring(0, 40));
  else if (f == "pause") focusPauseToggle();
  else if (f == "stop") focusStop();
  for (int i = 0; i < M_COUNT; i++)
    if (server.arg("mood") == MOOD_NAMES[i]) { setMood((Mood)i, 10000); setScreen(S_EYES); }
  if (server.hasArg("next")) { closeAlert(); nextScreen(); }
  if (server.hasArg("zoom")) toggleZoom();
  if (server.hasArg("refresh")) googleNow = true;
  sendState();
}

void readSetting(const char* key, int& v, int lo, int hi) {
  if (server.hasArg(key)) v = constrain(server.arg(key).toInt(), lo, hi);
}

void handleSettings() {
  readSetting("idle", cfg.idleMin, 0, 120);
  readSetting("rotate", cfg.rotateSec, 0, 600);
  readSetting("bright", cfg.bright, 1, 255);
  readSetting("ns", cfg.nightStart, 0, 23);
  readSetting("ne", cfg.nightEnd, 0, 23);
  readSetting("fmin", cfg.focusMin, 1, 180);
  readSetting("bmin", cfg.breakMin, 1, 60);
  if (server.hasArg("night")) cfg.night = server.arg("night") == "1";
  saveSettings();
  applyBrightness();
  activity();
  sendState();
}

void setupWeb() {
  server.on("/", [] { server.send(200, "text/html", PAGE); });
  server.on("/api/state", sendState);
  server.on("/api/do", HTTP_POST, handleDo);
  server.on("/api/settings", HTTP_POST, handleSettings);
  server.begin();
}
#endif
