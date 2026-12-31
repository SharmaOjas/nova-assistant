#if ENABLE_LEGACY_GOOGLE
// Gmail + Google Calendar, read from each account's Apps Script link (see nova_gmail.gs).
// Runs on the other CPU core together with the plane fetching, so the screen never freezes.

void fetchGoogle(bool cal) {
  xSemaphoreTake(lock, portMAX_DELAY);
  AcctMail got[NUM_ACCOUNTS];
  memcpy(got, acctMail, sizeof(got));
  xSemaphoreGive(lock);

  MailNews fresh = {};
  CalEvent best = {};
  bool calOk = false;
  int total = 0;
  for (int i = 0; i < NUM_ACCOUNTS; i++) {
    MailAccount& a = ACCOUNTS[i];
    if (strstr(a.url, "PASTE_")) continue;  // not set up yet
    WiFiClientSecure client; client.setInsecure();
    HTTPClient http;
    http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);  // Google answers via a redirect
    http.setConnectTimeout(15000);
    http.begin(client, String(a.url) + "&since=" + a.lastT + (cal ? "&cal=1" : ""));
    int code = http.GET();
    String payload = (code == 200) ? http.getString() : "";
    http.end();  // free TLS buffers before allocating JsonDocument
    if (payload.length()) {
      JsonDocument doc;
      if (!deserializeJson(doc, payload) && doc["error"].isNull()) {
        a.unread = doc["unread"];  // unread today
        got[i].today = a.unread;
        if (!a.unread) { got[i].from[0] = got[i].subj[0] = 0; }
        else if (doc["from"].is<const char*>()) {  // only sent when the newest mail changed
          strlcpy(got[i].from, doc["from"], sizeof(got[i].from));
          strlcpy(got[i].subj, doc["subj"], sizeof(got[i].subj));
        }
        JsonObject ai = doc["ai"];
        if (!ai.isNull()) {
          AcctMail& g = got[i];
          uint32_t t = ai["t"];
          if (a.checked && t > g.aiT && !ai["alert"].isNull()) {  // new important mail: alert with its gist
            fresh.has = true;
            fresh.count += ai["fresh"] | 1;
            snprintf(fresh.acct, sizeof(fresh.acct), "%s !", a.label);
            strlcpy(fresh.from, ai["alert"]["who"] | "", sizeof(fresh.from));
            strlcpy(fresh.subj, ai["alert"]["gist"] | "", sizeof(fresh.subj));
          }
          g.hasAi = true;
          g.aiT = t;
          g.aiN = ai["n"];
          strlcpy(g.aiSum, ai["sum"] | "", sizeof(g.aiSum));
          g.aiItems = 0;
          for (JsonObject it : ai["items"].as<JsonArray>()) {
            if (g.aiItems == 3) break;
            strlcpy(g.aiWho[g.aiItems], it["who"] | "", sizeof(g.aiWho[0]));
            strlcpy(g.aiGist[g.aiItems], it["gist"] | "", sizeof(g.aiGist[0]));
            g.aiItems++;
          }
        }
        int f = doc["fresh"];
        if (a.checked && f > 0 && !got[i].hasAi) {  // with AI only important mail alerts; first check only remembers
          if (!fresh.has) {
            fresh.has = true;
            strlcpy(fresh.acct, a.label, sizeof(fresh.acct));
            strlcpy(fresh.from, got[i].from, sizeof(fresh.from));
            strlcpy(fresh.subj, got[i].subj, sizeof(fresh.subj));
          }
          fresh.count += f;
        }
        a.lastT = doc["t"];
        a.checked = true;
        if (cal) {
          calOk = true;
          JsonObject e = doc["ev"];
          if (!e.isNull() && (!best.has || e["start"].as<uint32_t>() < best.start)) {
            best.has = true;
            best.start = e["start"];
            best.end = e["end"];
            strlcpy(best.title, e["title"] | "Event", sizeof(best.title));
          }
        }
      }
    }
    total += a.unread;
  }

  xSemaphoreTake(lock, portMAX_DELAY);
  memcpy(acctMail, got, sizeof(got));
  unread = total;
  if (fresh.has) {
    if (news.has) fresh.count += news.count;  // not shown yet: add them up
    news = fresh;
  }
  if (calOk) ev = best;
  xSemaphoreGive(lock);
}

void fetchTask(void*) {
  unsigned long lastMail = 0, lastCal = 0, lastPlanes = 0;
  for (;;) {
    if (WiFi.isConnected()) {
      unsigned long ms = millis();
      bool calDue = googleNow || !lastCal || ms - lastCal > CAL_EVERY_MS;
      if (calDue || !lastMail || ms - lastMail > MAIL_EVERY_MS) {
        googleNow = false;
        lastMail = ms;
        if (calDue) lastCal = ms;
        fetchGoogle(calDue);
      }
      static unsigned long lastSum = 0;  // iPhone notification summary: every 10 min if there's news
      xSemaphoreTake(lock, portMAX_DELAY);
      bool sumDue = notifNew > 0 && (!lastSum || millis() - lastSum > 600000);
      xSemaphoreGive(lock);
      if (notifSumNow || sumDue) {
        notifSumNow = false;
        lastSum = millis();
        summarizeNotifs();
      }
      if (radarVisible && (planesNow || !lastPlanes || millis() - lastPlanes > REFRESH_MS)) {
        planesNow = false;
        lastPlanes = millis();
        fetchPlanes();
      }
    }
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}
#endif
