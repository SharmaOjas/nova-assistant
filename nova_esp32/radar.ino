#if ENABLE_RADAR
// Airport approach radar: Mumbai airport in the middle, your home (little house) near the top.
// Every plane shows a heading line and a dotted trail of where it has been.
// Hold the touch sensor on this page to switch between close-up and wide view.

const float APT_LAT = 19.0905, APT_LON = 72.8686;  // runway crossing, Mumbai airport
const float ZOOMS[] = {5.0, 2.5};                    // pixels per km: close-up, wide
const int MAP_H = 47;                                // map rows; flight details below
int zoom = 0;
float sweep = 0;
char radarStatus[24] = "";  // last download problem, shown instead of "Scanning"
unsigned long planesPauseUntil = 0, lastOpenSky = 0, openSkyPauseUntil = 0;
bool usingOpenSky = false;
const unsigned long OPENSKY_MS = 20000;  // OpenSky free tier: 400 credits/day, so poll every 20s when needed

// Mumbai airport runways 09/27 and 14/32 (approximate ends)
const float RUNWAYS[2][4] = {{19.0881, 72.8507, 19.0919, 72.8826},
                             {19.0986, 72.8614, 19.0806, 72.8771}};

float kmEast(float lon) { return (lon - APT_LON) * 111.32 * cos(APT_LAT * DEG_TO_RAD); }
float kmNorth(float lat) { return (lat - APT_LAT) * 110.57; }

// Airport row on screen, chosen so home sits ~6px from the top in close-up view
int airportY() { return constrain(6 + (int)(kmNorth(HOME_LAT) * ZOOMS[0]), 10, 40); }

void toScreen(float e, float n, int& x, int& y) {
  float s = ZOOMS[zoom];
  x = 64 + ox + (int)lround(e * s);
  y = airportY() + oy - (int)lround(n * s);
}

void toggleZoom() {
  zoom = (zoom + 1) % 2;
  lastOpenSky = 0;   // refetch immediately when using OpenSky
  planesNow = true;  // refetch: the visible area changed
}

// Looks up route + real flight number, e.g. IGO219 -> 6E219, DEL>CCU
void lookupRoute(Plane& p) {
  strcpy(p.route, "no route");
  String payload;
  {
    WiFiClientSecure client; client.setInsecure();  // public data, skip cert check
    HTTPClient http;
    http.setConnectTimeout(15000);
    http.setTimeout(8000);
    http.begin(client, String("https://api.adsbdb.com/v0/callsign/") + p.call);
    if (http.GET() == 200) payload = http.getString();
    http.end();  // free TLS buffers before allocating JsonDocuments
  }
  if (payload.length()) {
    JsonDocument filter;
    filter["response"]["flightroute"]["callsign_iata"] = true;
    filter["response"]["flightroute"]["origin"]["iata_code"] = true;
    filter["response"]["flightroute"]["destination"]["iata_code"] = true;
    JsonDocument doc;
    if (!deserializeJson(doc, payload, DeserializationOption::Filter(filter))) {
      JsonObject r = doc["response"]["flightroute"];
      const char* from = r["origin"]["iata_code"] | "";
      const char* to = r["destination"]["iata_code"] | "";
      if (*from && *to) snprintf(p.route, sizeof(p.route), "%s>%s", from, to);
      strlcpy(p.flightNo, r["callsign_iata"] | p.call, sizeof(p.flightNo));
    }
  }
}

// Free live flight data. adsb.fi allows ~1 request/second; adsb.lol only 500 a day, so it's the backup.
struct FlightSource { const char* url; const char* list; bool http10; };
const FlightSource SOURCES[] = {
  {"https://opendata.adsb.fi/api/v2/lat/%.4f/lon/%.4f/dist/%d", "aircraft", true},
  {"https://api.adsb.lol/v2/point/%.4f/%.4f/%d", "ac", false},  // adsb.lol rejects HTTP/1.0 (426)
};
// Reads the plane list straight off the connection (no big copy in memory: Bluetooth needs room too)
int download(const char* url, const char* list, bool http10, JsonDocument& doc) {
  WiFiClientSecure client; client.setInsecure();  // public data, skip cert check
  HTTPClient http;
  if (http10) http.useHTTP10(true);  // plain (not chunked) reply, so it can be read as a stream
  http.setConnectTimeout(15000);     // Wi-Fi is slower while sharing the radio with Bluetooth
  http.setTimeout(10000);
  http.begin(client, url);
  int code = http.GET();
  if (code == 200) {
    JsonDocument filter;
    if (list) {
      for (const char* k : {"hex", "flight", "alt_baro", "t", "lat", "lon", "track", "baro_rate"}) filter[list][0][k] = true;
    } else {
      filter["states"][0] = true;
    }
    if (http10 || http.getSize() >= 0) {
      if (deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter))) code = -100;
    } else {
      String body = http.getString();
      http.end();
      if (deserializeJson(doc, body, DeserializationOption::Filter(filter))) code = -100;
      return code;
    }
  }
  http.end();
  return code;
}

void addPlane(Plane* found, int& n, float homeE, float homeN,
              const char* hex, const char* call, const char* type,
              float lat, float lon, int alt, int rate, float track) {
  if (n >= MAX_PLANES) return;
  float e = kmEast(lon), north = kmNorth(lat);
  int x, y;
  toScreen(e, north, x, y);
  if (x < 0 || x > 127 || y < 0 || y > MAP_H) return;  // only planes you can see on the map
  Plane& p = found[n];
  p.e = e;
  p.n = north;
  p.km = sqrt(sq(p.e - homeE) + sq(p.n - homeN));
  p.track = track;
  p.alt = alt;
  p.rate = rate;
  strlcpy(p.hex, hex, sizeof(p.hex));
  strlcpy(p.call, call, sizeof(p.call));
  for (int i = strlen(p.call) - 1; i >= 0 && p.call[i] == ' '; i--) p.call[i] = 0;  // trim spaces
  strlcpy(p.type, type[0] ? type : "?", sizeof(p.type));
  strlcpy(p.flightNo, p.call[0] ? p.call : "UNKNOWN", sizeof(p.flightNo));
  p.route[0] = 0;
  p.trailN = 0;
  for (int j = 0; j < planeCount; j++) {  // same plane as last time: keep its trail and route
    Plane& old = planes[j];
    if (strcmp(old.hex, p.hex) != 0) continue;
    memcpy(p.te, old.te, sizeof(p.te)); memcpy(p.tn, old.tn, sizeof(p.tn));
    p.trailN = old.trailN;
    if (p.trailN == TRAIL) {  // full: drop the oldest dot
      memmove(p.te, p.te + 1, sizeof(float) * (TRAIL - 1));
      memmove(p.tn, p.tn + 1, sizeof(float) * (TRAIL - 1));
      p.trailN--;
    }
    p.te[p.trailN] = old.e; p.tn[p.trailN] = old.n; p.trailN++;
    if (old.route[0]) { strcpy(p.route, old.route); strcpy(p.flightNo, old.flightNo); }
  }
  n++;
}

int fetchOpenSky(Plane* found, int& n, float homeE, float homeN) {
  float s = ZOOMS[zoom];
  float dLon = (64.0 / s) / (111.32 * cos(APT_LAT * DEG_TO_RAD)) + 0.01;
  float nTop = airportY() / s / 110.57 + 0.01;
  float nBot = (MAP_H - airportY()) / s / 110.57 + 0.01;
  char url[128];
  snprintf(url, sizeof url,
           "https://opensky-network.org/api/states/all?lamin=%.3f&lomin=%.3f&lamax=%.3f&lomax=%.3f",
           APT_LAT - nBot, APT_LON - dLon, APT_LAT + nTop, APT_LON + dLon);
  JsonDocument doc;
  int code = download(url, nullptr, true, doc);
  lastOpenSky = millis();
  if (code == 200) {
    for (JsonArray a : doc["states"].as<JsonArray>()) {
      if ((a[8] | true) || a[7].isNull() || a[5].isNull() || a[6].isNull()) continue;  // skip planes on ground
      addPlane(found, n, homeE, homeN,
               a[0] | "", a[1] | "", "?",
               a[6].as<float>(), a[5].as<float>(),
               (int)lround(a[7].as<float>() * 3.28084),
               a[11].isNull() ? 0 : (int)lround(a[11].as<float>() * 196.85),
               a[10].isNull() ? -1.0f : a[10].as<float>());
    }
  }
  return code;
}

void fetchPlanes() {
  float s = ZOOMS[zoom];
  int radiusNm = (int)ceil(sqrt(sq(64 / s) + sq(MAP_H / s)) / 1.852) + 1;  // covers the whole map
  float homeE = kmEast(HOME_LON), homeN = kmNorth(HOME_LAT);
  static Plane found[MAX_PLANES];
  int n = 0;
  const char* list = nullptr;
  int code = 0;

  if ((long)(millis() - planesPauseUntil) >= 0) {
    JsonDocument doc;
    for (auto& src : SOURCES) {  // first source that answers wins
      char url[96];
      snprintf(url, sizeof url, src.url, APT_LAT, APT_LON, radiusNm);
      doc.clear();
      code = download(url, src.list, src.http10, doc);
      if (code == 200) { list = src.list; break; }
    }
    if (code == 429) planesPauseUntil = millis() + 60000;
    if (list) {
      for (JsonObject a : doc[list].as<JsonArray>()) {
        if (!a["alt_baro"].is<int>() || a["lat"].isNull()) continue;  // skip planes on ground
        addPlane(found, n, homeE, homeN,
                 a["hex"] | "", a["flight"] | "", a["t"] | "?",
                 a["lat"].as<float>(), a["lon"].as<float>(),
                 a["alt_baro"], a["baro_rate"] | 0, a["track"] | -1.0f);
      }
    }
  }  // free JsonDocument before OpenSky or route lookups open more TLS connections

  if (n > 0) {
    usingOpenSky = false;
    radarStatus[0] = 0;
  } else {
    bool openSkyOk = (long)(millis() - openSkyPauseUntil) >= 0;
    bool openSkyDue = !lastOpenSky || millis() - lastOpenSky >= OPENSKY_MS;
    if (usingOpenSky && planeCount > 0 && list && !openSkyDue) return;  // keep showing OpenSky planes between 20s polls
    int osCode = (openSkyOk && openSkyDue) ? fetchOpenSky(found, n, homeE, homeN) : 0;
    if (osCode == 429) openSkyPauseUntil = millis() + 300000;
    if (osCode == 200) {
      usingOpenSky = n > 0;
      radarStatus[0] = 0;
    } else if (!list) {
      int err = osCode ? osCode : code;
      if (err == 429) strcpy(radarStatus, "Busy, retry in 1 min");
      else if (err == -100) strcpy(radarStatus, "Bad data, retrying");
      else snprintf(radarStatus, sizeof radarStatus, "Err %d, %uk free", err, (unsigned)(ESP.getMaxAllocHeap() / 1024));
      return;
    } else {
      usingOpenSky = false;
      radarStatus[0] = 0;
    }
  }

  // closest to home first
  for (int i = 1; i < n; i++)
    for (int j = i; j > 0 && found[j].km < found[j - 1].km; j--) {
      Plane t = found[j]; found[j] = found[j - 1]; found[j - 1] = t;
    }

  int lookups = 0;  // at most 4 new route lookups per refresh
  for (int i = 0; i < n; i++) {
    Plane& p = found[i];
    if (!p.call[0]) strcpy(p.route, "no route");
    else if (!p.route[0] && lookups < 4) { lookupRoute(p); lookups++; }
  }

  xSemaphoreTake(lock, portMAX_DELAY);
  memcpy(planes, found, sizeof(Plane) * n);
  planeCount = n; fetchedOnce = true;
  int keep = 0;  // stay on the same plane if it's still there
  for (int i = 0; i < n; i++) if (selHex[0] && strcmp(planes[i].hex, selHex) == 0) keep = i;
  selectPlane(keep);
  xSemaphoreGive(lock);
}

void dottedCircle(int cx, int cy, float r) {
  int dots = max(8, (int)(TWO_PI * r / 4));
  for (int i = 0; i < dots; i++) {
    float a = TWO_PI * i / dots;
    int y = cy + r * sin(a);
    if (y <= MAP_H) oled.drawPixel(cx + r * cos(a), y, W);
  }
}

void drawRadar() {
  int ax, ay, hx, hy;
  toScreen(0, 0, ax, ay);
  toScreen(kmEast(HOME_LON), kmNorth(HOME_LAT), hx, hy);
  oled.clearDisplay();
  oled.setTextSize(1);

  int ringR = min(ay - oy, MAP_H - (ay - oy)) - 1;  // biggest ring that fits fully on the map
  dottedCircle(ax, ay, ringR);
  dottedCircle(ax, ay, ringR / 2);
  for (auto& rw : RUNWAYS) {  // runways, 2px thick
    int x1, y1, x2, y2;
    toScreen(kmEast(rw[1]), kmNorth(rw[0]), x1, y1);
    toScreen(kmEast(rw[3]), kmNorth(rw[2]), x2, y2);
    oled.drawLine(x1, y1, x2, y2, W);
    oled.drawLine(x1, y1 + 1, x2, y2 + 1, W);
  }
  oled.drawTriangle(hx - 3, hy, hx + 3, hy, hx, hy - 3, W);  // home
  oled.drawRect(hx - 2, hy, 5, 3, W);
  oled.drawLine(ax, ay, ax + 90 * cos(sweep), ay + 90 * sin(sweep), W);  // radar sweep
  sweep += 0.08;
  if (sweep > TWO_PI) sweep -= TWO_PI;

  xSemaphoreTake(lock, portMAX_DELAY);
  for (int i = 0; i < planeCount; i++) {
    Plane& p = planes[i];
    int x, y, tx, ty;
    for (int t = 0; t < p.trailN; t++) { toScreen(p.te[t], p.tn[t], tx, ty); oled.drawPixel(tx, ty, W); }
    toScreen(p.e, p.n, x, y);
    if (p.track >= 0) {  // heading line: where it's going next
      float r = p.track * DEG_TO_RAD;
      oled.drawLine(x, y, x + 7 * sin(r), y - 7 * cos(r), W);
    }
    if (i == sel) { oled.fillRect(x - 3, y - 3, 7, 7, B); oled.drawRect(x - 3, y - 3, 7, 7, W); oled.drawPixel(x, y, W); }
    else oled.fillCircle(x, y, 1, W);
  }

  oled.fillRect(0, MAP_H + 1, 128, 64 - MAP_H - 1, B);  // details area
  if (radarStatus[0]) { at(0, 52); oled.print(radarStatus); }
  else if (!fetchedOnce) { at(0, 52); oled.print("Scanning the sky..."); }
  else if (!planeCount) { at(0, 52); oled.print(zoom ? "No planes nearby" : "No planes. Hold=wide"); }
  else {
    Plane& p = planes[sel];
    char b[24];
    snprintf(b, sizeof b, "%s %s", p.flightNo, p.route[0] ? p.route : "...");
    at(0, 48); oled.print(b);
    snprintf(b, sizeof b, "%d/%d", sel + 1, planeCount);
    at(128 - 6 * strlen(b), 48); oled.print(b);
    const char* trend = p.rate < -300 ? "\x19" : p.rate > 300 ? "\x18" : "";  // descending / climbing
    snprintf(b, sizeof b, "%dft%s %.1fkm %s", p.alt, trend, p.km, p.type);
    at(0, 56); oled.print(b);
  }
  xSemaphoreGive(lock);
}
#endif
