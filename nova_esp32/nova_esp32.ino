// Nova - personal desk assistant (ESP32 + 128x64 OLED + touch sensor)
// Your settings: config.h.  Other tabs: eyes, google (mail + calendar), radar, screens, web.
//
// Touch  tap  = next page: plane 1 > plane 2 > ... > mail (each account) > iPhone > clock >
//               calendar > focus > message > eyes > back to radar.
//               Also wakes Nova from the eyes / night, and closes alerts.
//        hold = action on this page: radar zoom in/out, focus start/pause,
//               eyes: pet Nova, mail/calendar: refresh now, clock: show address,
//               message: clear, iPhone: summarize notifications now, music: play/pause.
//        Incoming call: tap = decline, hold = answer.

#include <WiFi.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <ArduinoOTA.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <Wire.h>
#include <Adafruit_SSD1306.h>
#include <time.h>
#include "config.h"

#ifndef ENABLE_TOUCH
#define ENABLE_TOUCH 0
#endif
#ifndef ENABLE_BLE
#define ENABLE_BLE 0
#endif
#ifndef ENABLE_RADAR
#define ENABLE_RADAR 0
#endif
#ifndef ENABLE_LEGACY_GOOGLE
#define ENABLE_LEGACY_GOOGLE 0
#endif
#ifndef ENABLE_LOCAL_WEB
#define ENABLE_LOCAL_WEB 0
#endif
#ifndef CLOUD_URL
#define CLOUD_URL "https://nova-assistant-jwl3.onrender.com/api/display"
#endif
#ifndef NOVA_API_KEY
#define NOVA_API_KEY ""
#endif

#if ENABLE_BLE
#include <NimBLEDevice.h>
#endif
#if ENABLE_LOCAL_WEB
#include "web_page.h"
#endif

#define W SSD1306_WHITE
#define B SSD1306_BLACK

const unsigned long REFRESH_MS = 5000;      // planes update (keep >= 3000)
const unsigned long MAIL_EVERY_MS = 60000;  // Gmail check
const unsigned long CAL_EVERY_MS = 300000;  // calendar check
const unsigned long ALERT_MS = 20000;       // how long an alert stays on screen
const unsigned long LONG_PRESS_MS = 700;    // hold this long = "hold"
const unsigned long NIGHT_WAKE_MS = 30000;  // a tap at night lights the screen this long
const int MAX_PLANES = 16;
const int TRAIL = 10;                       // trail dots per plane (one per refresh)
#if ENABLE_LEGACY_GOOGLE
const int NUM_ACCOUNTS = sizeof(ACCOUNTS) / sizeof(ACCOUNTS[0]);
#else
const int NUM_ACCOUNTS = 1;
#endif

enum Screen { S_RADAR, S_MAIL, S_PHONE, S_MUSIC, S_CLOCK, S_CALENDAR, S_FOCUS, S_MESSAGE, S_EYES, S_COUNT };
const char* SCREEN_NAMES[] = {"radar", "mail", "phone", "music", "clock", "calendar", "focus", "message", "eyes"};
enum Phase { F_IDLE, F_FOCUS, F_BREAK };
enum Mood { M_NEUTRAL, M_HAPPY, M_TIRED, M_SURPRISED, M_LOVE, M_ANGRY, M_SLEEPY, M_COUNT };
const char* MOOD_NAMES[] = {"neutral", "happy", "tired", "surprised", "love", "angry", "sleepy"};

struct Plane {
  float e, n, km, track;  // km east/north of the airport, km from home, heading (-1 = unknown)
  int alt, rate;          // feet, feet/min (+ climbing, - descending)
  char hex[7], call[9], flightNo[9], type[6], route[12];
  float te[TRAIL], tn[TRAIL]; uint8_t trailN;  // where it has been
};
struct AcctMail {
  int today; char from[22], subj[85];
  bool hasAi; uint32_t aiT; int aiN, aiItems;   // Gemini's digest of important mail (nova_gmail.gs)
  char aiSum[61], aiWho[3][21], aiGist[3][61];
};
struct MailNews { bool has; int count; char acct[13], from[22], subj[85]; };
struct CalEvent { bool has; char title[41]; uint32_t start, end; };
struct Alert { bool on, mail; String head, tag, line, body; unsigned long start; };
struct Settings { int idleMin, rotateSec, bright; bool night; int nightStart, nightEnd, focusMin, breakMin; };
struct CloudDisplay {
  bool hasCloud;
  bool online;
  char mode[12];
  Mood mood;
  char icon[96];
  char title[24];
  char subtitle[24];
  int priority;
  unsigned long ttlMs;
  unsigned long fetchedAt;
  unsigned long arrivedAt;
};

Adafruit_SSD1306 oled(128, 64, &Wire, -1);
WebServer server(80);
Preferences prefs;
Settings cfg;

// Written by the fetch task (other CPU core): always read/write under `lock`
SemaphoreHandle_t lock;
Plane planes[MAX_PLANES];
int planeCount = 0, sel = 0;
char selHex[7] = "";
bool fetchedOnce = false;
int unread = 0;  // unread today, all accounts
AcctMail acctMail[NUM_ACCOUNTS] = {};
MailNews news = {};
CalEvent ev = {};
volatile bool radarVisible = false, googleNow = false, planesNow = false;

// iPhone (iphone tab)
const int MAX_NOTIFS = 12;

struct Notif { char app[13], title[33], msg[251]; uint32_t t; };
struct Call { bool ringing; uint32_t uid; char who[33]; };
struct Music { bool playing; char title[41], artist[41]; };

// Shared with the main loop / fetch task: read and write under `lock`
Notif notifs[MAX_NOTIFS];  // newest first
int notifN = 0, notifNew = 0;    // stored / arrived since the last summary
Notif notifAlert = {};          // newest one, waiting for the main loop to show it
bool notifAlertHas = false;
Call call = {};
char notifSum[81] = "";
volatile bool phoneLinked = false, notifSumNow = false;

volatile int phoneAction = -1;  // 0 answer, 1 decline: done by the phone task
Music music = {};               // what the iPhone is playing (Apple Media Service)
volatile int musicCmd = -1;     // 2 play/pause, 3 next, 4 previous
int phoneBattery = -1;          // iPhone battery %, -1 = unknown

// Main loop only
Screen screen = S_RADAR, shown = S_RADAR;
int mailIdx = 0;
int subIdx = 0;             // which item inside a page (important mail, notification)
unsigned long subAt = 0;    // when it appeared: long text scrolls from here
String message;
unsigned long lastActivity = 0, lastRotate = 0, nightWakeAt = 0;
bool displayOn = true;
int ox = 0, oy = 0;  // 1px picture shift against burn-in
Alert alert;
MailNews held = {};  // mail waiting for the end of focus / night
int tapCount = 0;

Phase phase = F_IDLE;
bool paused = false;
unsigned long phaseStart = 0, phaseLen = 0, pausedLeft = 0;
String focusTask;
int todayFocusMin = 0, sessions = 0, todayYday = -1;

Mood mood = M_NEUTRAL;
bool moodSet = false;
unsigned long moodUntil = 0;

// ---------------- helpers ----------------

bool localNow(struct tm& t) {
  time_t n = time(nullptr);
  localtime_r(&n, &t);
  return n > 1700000000;  // false until the clock has synced
}

void show(String text) {
  oled.clearDisplay();
  oled.setTextSize(1);
  oled.setCursor(0, 0);
  oled.println(text);
  oled.display();
}

void envelope(int x, int y, uint16_t c) {
  oled.drawRect(x, y, 8, 6, c);
  oled.drawLine(x, y, x + 3, y + 3, c);
  oled.drawLine(x + 7, y, x + 4, y + 3, c);
}

bool isNight() {
  struct tm t;
  if (!cfg.night || cfg.nightStart == cfg.nightEnd || !localNow(t)) return false;
  int h = t.tm_hour;
  return cfg.nightStart < cfg.nightEnd ? (h >= cfg.nightStart && h < cfg.nightEnd)
                                       : (h >= cfg.nightStart || h < cfg.nightEnd);
}

bool focusRunning() { return phase != F_IDLE && !paused; }
bool quietTime() { return (phase == F_FOCUS && !paused) || isNight(); }  // hold mail alerts

bool idleNow() {
  return cfg.idleMin > 0 && !focusRunning() && millis() - lastActivity > cfg.idleMin * 60000UL;
}

void activity() {
  lastActivity = lastRotate = millis();
  if (isNight()) nightWakeAt = millis();
}

void selectPlane(int i) {  // call with lock held
  sel = i;
  strcpy(selHex, planeCount ? planes[sel].hex : "");
}

void setScreen(Screen s) {
  if (s == S_RADAR) { xSemaphoreTake(lock, portMAX_DELAY); selectPlane(0); xSemaphoreGive(lock); }
  if (s == S_MAIL) mailIdx = 0;
  subIdx = 0;
  subAt = millis();
  screen = s;
  lastRotate = millis();
}

bool hasMusic() {
  xSemaphoreTake(lock, portMAX_DELAY);
  bool m = phoneLinked && music.title[0];
  xSemaphoreGive(lock);
  return m;
}

int mailPages(int i) {
  xSemaphoreTake(lock, portMAX_DELAY);
  int n = acctMail[i].hasAi && acctMail[i].today ? 1 + acctMail[i].aiItems : 1;
  xSemaphoreGive(lock);
  return n;
}

int phonePages() {
  xSemaphoreTake(lock, portMAX_DELAY);
  int n = phoneLinked ? 1 + notifN : 1;
  xSemaphoreGive(lock);
  return n;
}

// Tap: walk through every plane, then every mail account, then the other pages
void nextScreen() {
  if (screen == S_RADAR) {
    xSemaphoreTake(lock, portMAX_DELAY);
    bool more = sel + 1 < planeCount;
    if (more) selectPlane(sel + 1);
    xSemaphoreGive(lock);
    if (more) return;
  }
  subAt = millis();
  if (screen == S_MAIL) {  // summary > each important mail > next account
    if (subIdx + 1 < mailPages(mailIdx)) { subIdx++; return; }
    if (mailIdx + 1 < NUM_ACCOUNTS) { mailIdx++; subIdx = 0; return; }
  }
  if (screen == S_PHONE && subIdx + 1 < phonePages()) { subIdx++; return; }  // summary > each notification
  Screen s = screen;
  do s = (Screen)((s + 1) % S_COUNT); while ((s == S_MESSAGE && !message.length()) || (s == S_MUSIC && !hasMusic()));
  setScreen(s);
}

void rotateScreens() {  // auto-rotate (Safari setting)
  if (!cfg.rotateSec || alert.on || idleNow() || focusRunning()) return;
  if (millis() - lastRotate < cfg.rotateSec * 1000UL) return;
  const Screen order[] = {S_RADAR, S_MAIL, S_PHONE, S_CLOCK, S_CALENDAR, S_EYES};
  int i = 0;
  while (i < 6 && order[i] != screen) i++;
  setScreen(order[(i + 1) % 6]);
}

void setMood(Mood m, unsigned long ms) { mood = m; moodSet = true; moodUntil = millis() + ms; }

Mood currentMood() {
  if (moodSet && (long)(millis() - moodUntil) < 0) return mood;
  moodSet = false;
  return M_HAPPY;  // Nova is happy by default; other moods only for a moment (or from Safari)
}

// ---------------- alerts ----------------

void showAlert(String head, String tag, String line, String body, bool mail) {
  alert = {true, mail, head, tag, line, body, millis()};
}

void closeAlert() {
  alert.on = false;
  oled.invertDisplay(false);
}

void checkNews() {  // new mail from the fetch task -> alert now, or hold it for later
  xSemaphoreTake(lock, portMAX_DELAY);
  MailNews n = news;
  news = {};
  xSemaphoreGive(lock);
  if (n.has) {
    held.has = true;
    held.count += n.count;
    strcpy(held.acct, n.acct); strcpy(held.from, n.from); strcpy(held.subj, n.subj);
  }
  if (held.has && !quietTime() && !alert.on) {
    showAlert(held.acct, held.count > 1 ? "+" + String(held.count - 1) : "", held.from, held.subj, true);
    held = {};
    setMood(M_SURPRISED, 30000);
  }
}

bool ringing() {
  xSemaphoreTake(lock, portMAX_DELAY);
  bool r = call.ringing;
  xSemaphoreGive(lock);
  return r;
}

void checkPhone() {  // new iPhone notification -> pop-up (not during focus / night)
  xSemaphoreTake(lock, portMAX_DELAY);
  Notif n = notifAlert;
  bool has = notifAlertHas;
  notifAlertHas = false;
  xSemaphoreGive(lock);
  if (has && !quietTime() && !alert.on) {
    showAlert(n.app, "iPhone", n.title, n.msg, false);
    setMood(M_SURPRISED, 10000);
  }
}

CalEvent copyEvent() {
  xSemaphoreTake(lock, portMAX_DELAY);
  CalEvent e = ev;
  xSemaphoreGive(lock);
  if (e.has && time(nullptr) >= (time_t)e.end) e.has = false;
  return e;
}

void checkCalendar() {  // reminder 10 min before and at the start
  static uint32_t warned = 0, started = 0;
  time_t n = time(nullptr);
  if (n < 1700000000 || alert.on) return;
  CalEvent e = copyEvent();
  if (!e.has) return;
  String times = hhmm(e.start) + " - " + hhmm(e.end);
  if ((time_t)e.start > n && e.start - n <= 600 && warned != e.start) {
    warned = e.start;
    showAlert("CALENDAR", "", "In " + String((e.start - n + 59) / 60) + " min", String(e.title) + "\n" + times, false);
  } else if (n >= (time_t)e.start && n < (time_t)e.start + 120 && started != e.start) {
    started = e.start;
    showAlert("CALENDAR", "NOW", "Starting now", String(e.title) + "\n" + times, false);
  }
}

// ---------------- focus timer ----------------

unsigned long phaseLeft() {
  if (phase == F_IDLE) return 0;
  if (paused) return pausedLeft;
  unsigned long done = millis() - phaseStart;
  return done >= phaseLen ? 0 : phaseLen - done;
}

void startPhase(Phase p, int minutes) {
  phase = p; paused = false;
  phaseLen = minutes * 60000UL;
  phaseStart = millis();
}

void focusStart(int minutes, String task) {
  focusTask = task;
  startPhase(F_FOCUS, minutes);
  setScreen(S_FOCUS);
  setMood(M_ANGRY, 3000);  // determined look
}

void focusPauseToggle() {
  if (phase == F_IDLE) return;
  if (paused) { phaseStart = millis() - (phaseLen - pausedLeft); paused = false; }
  else { pausedLeft = phaseLeft(); paused = true; }
}

void focusStop() {
  if (phase == F_FOCUS) todayFocusMin += (phaseLen - phaseLeft()) / 60000;
  phase = F_IDLE; paused = false;
}

void focusTick() {
  if (!focusRunning() || phaseLeft() > 0) return;
  if (phase == F_FOCUS) {
    todayFocusMin += phaseLen / 60000;
    sessions++;
    startPhase(F_BREAK, cfg.breakMin);
    setMood(M_HAPPY, 60000);
    showAlert("FOCUS", "DONE", "Great work!", "Take a " + String(cfg.breakMin) + " min break.\nToday: " + String(todayFocusMin) + " min", false);
  } else {
    phase = F_IDLE;
    showAlert("BREAK", "OVER", "Ready for more?", "Hold the sensor on the\nFocus page to start.", false);
  }
}

// ---------------- touch ----------------

// Built-in capacitive touch: the reading drops when a finger touches the pin (or a wire / foil on it)
const float TOUCH_DROP = 0.7;  // touched when reading < 70% of normal. Raise to 0.8 if taps are missed
float touchBase = 0;
int touchVal = 0;

#if ENABLE_TOUCH
void calibrateTouch() {
  long sum = 0;
  for (int i = 0; i < 20; i++) { sum += touchRead(TOUCH_PIN); delay(10); }
  touchBase = sum / 20.0;
}

bool touched() {
  static unsigned long lastRead = 0;
  static bool state = false;
  if (millis() - lastRead < 15) return state;  // read ~60x a second
  lastRead = millis();
  touchVal = (touchRead(TOUCH_PIN) + touchRead(TOUCH_PIN) + touchRead(TOUCH_PIN)) / 3;
  state = touchVal < touchBase * TOUCH_DROP;
  if (!state) touchBase += (touchVal - touchBase) * 0.01;  // follow slow changes (humidity, wire moved)
  return state;
}

void onTap() {
  tapCount++;
  if (ringing()) { phoneAction = 1; activity(); return; }  // decline the call
  bool wasIdle = idleNow(), wasDark = !displayOn;
  activity();
  if (wasDark) return;                    // night: first tap only lights the screen
  if (alert.on) { closeAlert(); return; }
  if (wasIdle) return;                    // eyes: tap wakes Nova to the last page
  nextScreen();
}

void onLongPress() {
  if (ringing()) { phoneAction = 0; activity(); return; }  // answer the call
  if (!displayOn) { activity(); return; }
  if (alert.on) { activity(); closeAlert(); return; }
  if (idleNow() || screen == S_EYES) { setMood(M_LOVE, 4000); return; }  // pet Nova, eyes stay
  activity();
  switch (screen) {
#if ENABLE_RADAR
    case S_RADAR: toggleZoom(); break;
#endif
    case S_FOCUS: if (phase == F_IDLE) focusStart(cfg.focusMin, focusTask); else focusPauseToggle(); break;
    case S_CLOCK: showAlert("NOVA", "", "Open in Safari:", "http://" + WiFi.localIP().toString() + "\nhttp://nova.local", false); break;
    case S_MAIL:
    case S_CALENDAR: googleNow = true; break;
    case S_MESSAGE: message = ""; setScreen(S_CLOCK); break;
    case S_PHONE: notifSumNow = true; break;
    case S_MUSIC: musicCmd = 2; break;
    default: break;
  }
}
#endif

void checkTouch() {
#if ENABLE_TOUCH
  static bool was = false, longFired = false;
  static unsigned long downAt = 0;
  bool now = touched();
  if (now && !was) { downAt = millis(); longFired = false; }
  if (now && !longFired && millis() - downAt > LONG_PRESS_MS) { longFired = true; onLongPress(); }
  if (!now && was && !longFired && millis() - downAt > 30) onTap();
  was = now;
#endif
}

// ---------------- settings ----------------

void loadSettings() {
  prefs.begin("nova", true);
  cfg.idleMin = prefs.getInt("idle", 3);
  cfg.rotateSec = prefs.getInt("rotate", 0);
  cfg.bright = prefs.getInt("bright", 160);
#if !ENABLE_LOCAL_WEB
  if (cfg.bright < 64) cfg.bright = 160;  // avoid stuck-dim OLED from legacy NVS settings
#endif
  cfg.night = prefs.getBool("night", true);
  cfg.nightStart = prefs.getInt("ns", 0);
  cfg.nightEnd = prefs.getInt("ne", 7);
  cfg.focusMin = prefs.getInt("fmin", 25);
  cfg.breakMin = prefs.getInt("bmin", 5);
  prefs.end();
}

void saveSettings() {
  prefs.begin("nova", false);
  prefs.putInt("idle", cfg.idleMin);
  prefs.putInt("rotate", cfg.rotateSec);
  prefs.putInt("bright", cfg.bright);
  prefs.putBool("night", cfg.night);
  prefs.putInt("ns", cfg.nightStart);
  prefs.putInt("ne", cfg.nightEnd);
  prefs.putInt("fmin", cfg.focusMin);
  prefs.putInt("bmin", cfg.breakMin);
  prefs.end();
}

void applyBrightness() {
  oled.ssd1306_command(SSD1306_SETCONTRAST);
  oled.ssd1306_command(cfg.bright);
}

// ---------------- display ----------------

void updatePower() {  // night mode: screen off unless tapped or an alert is showing
  bool want = !isNight() || millis() - nightWakeAt < NIGHT_WAKE_MS || alert.on || ringing();
  if (want == displayOn) return;
  displayOn = want;
  oled.ssd1306_command(want ? SSD1306_DISPLAYON : SSD1306_DISPLAYOFF);
}

void render() {
  updatePower();
  if (!displayOn) { radarVisible = false; return; }
  if (alert.on && millis() - alert.start > ALERT_MS) closeAlert();
  if (ringing()) {
    radarVisible = false;
    drawCall();
  } else if (alert.on) {
    radarVisible = false;
    drawAlert();
  } else {
    shown = idleNow() ? S_EYES : screen;
    radarVisible = shown == S_RADAR;
    switch (shown) {
#if ENABLE_RADAR
      case S_RADAR: drawRadar(); break;
#endif
      case S_MAIL: drawMail(); break;
      case S_PHONE: drawPhone(); break;
      case S_MUSIC: drawMusic(); break;
      case S_CLOCK: drawClock(); break;
      case S_CALENDAR: drawCalendar(); break;
      case S_FOCUS: drawFocus(); break;
      case S_MESSAGE: drawMessage(); break;
      default: drawEyes(); break;
    }
  }
#if ENABLE_TOUCH
  if (touched()) oled.fillCircle(125, 2, 2, alert.on ? B : W);  // shows Nova feels your finger
#endif
  oled.display();
}

void setup() {
  Serial.begin(115200);
  Wire.begin(21, 22);
  Wire.setClock(400000);
  Wire.beginTransmission(0x3C);
  byte i2cErr = Wire.endTransmission();
  Serial.printf("\n[Nova] OLED 0x3C I2C err=%u\n", i2cErr);
  bool oledOk = oled.begin(SSD1306_SWITCHCAPVCC, 0x3C);
  Serial.printf("[Nova] oled.begin=%d bright=%d\n", oledOk, cfg.bright);
  oled.setTextColor(W);
  oled.cp437(true);  // proper arrow symbols
  loadSettings();
  applyBrightness();
  show("Nova\n\nConnecting to WiFi...");
#if ENABLE_TOUCH
  calibrateTouch();  // learns the "not touched" reading: don't touch D27 while Nova starts
#endif

  WiFi.begin(WIFI_NAME, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) delay(300);
  Serial.printf("[Nova] WiFi IP=%s\n", WiFi.localIP().toString().c_str());
  configTzTime(TIMEZONE, "pool.ntp.org", "time.google.com");

  // Upload new code over Wi-Fi: Arduino IDE > Tools > Port > "nova"
  ArduinoOTA.setHostname("nova");
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([] { show("Updating Nova...\nDon't unplug me"); });
  ArduinoOTA.onProgress([](unsigned int done, unsigned int total) {
    oled.fillRect(0, 40, 128 * done / total, 8, W);
    oled.display();
  });
  ArduinoOTA.begin();  // also starts mDNS: http://nova.local
  MDNS.addService("http", "tcp", 80);

  lock = xSemaphoreCreateMutex();
#if ENABLE_BLE
  setupPhone();  // Bluetooth link to the iPhone (iphone tab)
#endif
#if ENABLE_LEGACY_GOOGLE || ENABLE_RADAR
  xTaskCreatePinnedToCore(fetchTask, "fetch", 12288, NULL, 1, NULL, 0);
#endif
  xTaskCreatePinnedToCore(cloudTask, "cloud", 10240, NULL, 1, NULL, 0);
#if ENABLE_LOCAL_WEB
  setupWeb();
#endif

  show("Nova Cloud Ready\n\nIP: " + WiFi.localIP().toString());
  delay(2000);
  activity();
  setMood(M_HAPPY, 5000);
}

void loop() {
#if ENABLE_LOCAL_WEB
  server.handleClient();
#endif
  ArduinoOTA.handle();
#if ENABLE_TOUCH
  checkTouch();
#endif

  static unsigned long lastShift = 0;  // burn-in: move picture 1px every 2 min
  static int step = 0;
  if (millis() - lastShift > 120000) {
    lastShift = millis();
    step = (step + 1) % 4;
    ox = (step == 1 || step == 2);
    oy = (step >= 2);
  }

  renderCloudDisplay();
  delay(16);
}
