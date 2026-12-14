#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#include <WiFiClient.h>
#include <WiFiUdp.h>
extern "C" {
#include <user_interface.h>
}
#include <Wire.h>
#include <time.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <ArduinoJson.h>
#include "config.h"

#define SCREEN_WIDTH 128
#define SCREEN_HEIGHT 64
#define OLED_RESET -1
#define OLED_ADDR 0x3C

#define SERIAL_BAUD 115200
#define MAX_TOOLS 4
#ifndef PAGE_MS
#define PAGE_MS 5000
#endif
#define LINE_MAX 4096 // payload serial com folga (heap aguenta; JSON ~1-2KB)
#define STALE_MS 90000
#define WIFI_TIMEOUT_MS 20000
#ifndef BUZZER_ENABLED
#define BUZZER_ENABLED 1
#endif
// Botao fisico opcional: ligue um push-button entre D6 (GPIO12) e GND.
// Curto = proxima pagina; longo (>=1s) = soneca do som por 1h (repetir cancela).
#ifndef BUDDY_BUTTON_PIN
#define BUDDY_BUTTON_PIN 12
#endif

Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);
WiFiClient wifiClient;
String agentUrl;

struct Tool {
  char id[16];
  char name[16];
  uint64_t total;
  uint64_t today;
  int8_t pct;       // % do limite, -1 = sem limite conhecido
  int8_t contextPct; // % do contexto ativo, -1 = indisponivel
  int16_t etaHours;  // horas projetadas ate o limite, -1 = indisponivel
  bool riskBeforeReset;
  char contextSource[10];
  uint32_t resetAt; // unix ts do reset da janela
  char window[5];   // janela do percentual: 5h, 7d etc.
  char project[20]; // basename do cwd da sessao mais recente
};

struct ModelSummary {
  char tool[12];
  char model[22];
  uint64_t tokens;
  uint64_t out;    // tokens de saída (sem cache/input)
  uint8_t share;   // % do uso de hoje
  uint64_t cache;
  float cost;
};

enum Transport : uint8_t { T_NONE, T_WIFI, T_USB };

Tool tools[MAX_TOOLS];
ModelSummary models[3];
uint8_t modelCount = 0;
uint8_t toolCount = 0;
uint64_t grandTotal = 0;
uint64_t grandToday = 0;
bool hasData = false;
uint32_t lastDataMs = 0;
Transport lastTransport = T_NONE;
bool agentActive = false;               // alguma CLI trabalhando agora (payload)
char agentActiveTool[16] = "";          // id da CLI ativa (ex.: "claude")
char lastActiveTool[16] = "";           // para detectar o inicio de um trabalho

char lineBuf[LINE_MAX];
uint16_t lineIdx = 0;

uint32_t pageStartMs = 0;
uint8_t pageIndex = 0;
bool displayDirty = true;

uint32_t nextBlinkMs = 2000;
bool blinking = false;
uint32_t blinkEndMs = 0;
uint32_t nextWorkAnimMs = 0;  // redesenho dos pontinhos de "trabalhando"
bool btnPressed = false;
uint32_t btnPressStartMs = 0;
bool btnLongDone = false;
uint32_t beepSnoozeUntilMs = 0;  // soneca local do som (botao longo)

bool wifiConnected = false;
uint32_t nextPollMs = 0;
uint32_t nextHeapLogMs = 0;
uint32_t minFreeHeap = UINT32_MAX;

// IP do agent em runtime - o agent anuncia via broadcast UDP quando muda
char agentHost[16] = AGENT_HOST;
uint16_t agentPort = AGENT_PORT;
WiFiUDP udp;

// ----------------------------------------------------------------- alertas
// faces: 0 neutro, 1 feliz (TOTAL), 2 OpenCode (quadrado de terminal),
//        3 Codex (oculos escuros), 4 Claude (estrela/starburst), 5 triste,
//        6 preocupado, 7 panico, 8 dormindo (modo noturno ocioso)
bool popupActive = false;
uint32_t popupEndMs = 0;
uint8_t popupFace = 1;
char popupL1[26];
char popupL2[26];

struct PendingAlert {
  char kind[12];
  char tool[16];
  char src[6];  // origem: cli / web
  uint8_t band;
  uint8_t pct;
  uint32_t ts;
};

const uint8_t ALERT_QUEUE_SIZE = 8;
const uint8_t SEEN_ALERT_KEYS = 16;
PendingAlert alertQueue[ALERT_QUEUE_SIZE];
uint8_t alertHead = 0;
uint8_t alertCount = 0;
uint32_t seenAlertKeys[SEEN_ALERT_KEYS] = {0};
uint8_t seenAlertIndex = 0;

// modo noturno: agente marca no payload entre 23h e 7h — o display escurece e
// bipes não críticos silenciam (limite >= 90% continua audível)
bool nightMode = false;

void applyNightContrast() {
  display.ssd1306_command(SSD1306_SETCONTRAST);
  display.ssd1306_command(nightMode ? 0x05 : 0xCF);
}

// sequenciador de bipes (pares freq,dur - freq 0 = silencio)
const uint16_t BP_LIMIT80[] = {880, 120, 0, 80, 880, 120};
const uint16_t BP_LIMIT90[] = {1046, 80, 0, 60, 1046, 80, 0, 60, 1046, 80};
const uint16_t BP_LIMIT100[] = {1318, 120, 987, 120, 1318, 120, 987, 120,
                                1318, 120, 987, 120, 1318, 300};
const uint16_t BP_DONE[] = {784, 110, 988, 110, 1318, 240};
const uint16_t BP_ATTENTION[] = {1046, 70, 0, 60, 1046, 70, 0, 160,
                                 1046, 70, 0, 60, 1046, 70, 0, 160, 1046, 70, 0, 60, 1046, 70};

const uint16_t* bzSeq = nullptr;
uint8_t bzLen = 0;
uint8_t bzIdx = 0;
uint32_t bzPhaseEnd = 0;

#if BUZZER_ENABLED
bool beepAllowedAtNight(const uint16_t* seq) {
  return seq == BP_LIMIT90 || seq == BP_LIMIT100;
}

template <size_t N>
void startBeep(const uint16_t (&seq)[N]) {
  if ((int32_t)(millis() - beepSnoozeUntilMs) < 0) {
    noTone(BUZZER_PIN);
    return;
  }
  if (nightMode && !beepAllowedAtNight(seq)) {
    noTone(BUZZER_PIN);
    return;
  }
  bzSeq = seq;
  bzLen = (uint8_t)N;
  bzIdx = 0;
  bzPhaseEnd = 0;
}
#else
template <size_t N>
void startBeep(const uint16_t (&)[N]) {}
#endif

void tickBeep() {
  if (!bzSeq) return;
  if ((int32_t)(millis() - bzPhaseEnd) < 0) return;
  if (bzIdx >= bzLen) {
    noTone(BUZZER_PIN);
    bzSeq = nullptr;
    return;
  }
  uint16_t freq = bzSeq[bzIdx];
  uint16_t dur = bzSeq[bzIdx + 1];
  if (freq) {
    tone(BUZZER_PIN, freq, dur);
  } else {
    noTone(BUZZER_PIN);
  }
  bzPhaseEnd = millis() + dur;
  bzIdx += 2;
}

void fmtTokens(uint64_t n, char* buf, size_t size) {
  if (n >= 1000000000ULL) {
    snprintf(buf, size, "%.2fB", (double)n / 1e9);
  } else if (n >= 1000000ULL) {
    snprintf(buf, size, "%.1fM", (double)n / 1e6);
  } else if (n >= 1000ULL) {
    snprintf(buf, size, "%.1fK", (double)n / 1e3);
  } else {
    snprintf(buf, size, "%llu", (unsigned long long)n);
  }
}

// ------------------------------------------------------------- icones

void drawWifiIcon(int16_t x0, int16_t y0) {
  int16_t cx = x0 + 6;
  int16_t cy = y0 + 10;
  display.fillCircle(cx, cy, 1, SSD1306_WHITE);
  for (uint8_t ri = 0; ri < 3; ri++) {
    int8_t r = 3 + ri * 3;
    for (int8_t a = -50; a <= 50; a += 5) {
      float rad = a * DEG_TO_RAD;
      int16_t px = cx + (int16_t)lroundf(r * sinf(rad));
      int16_t py = cy - (int16_t)lroundf(r * cosf(rad));
      display.drawPixel(px, py, SSD1306_WHITE);
    }
  }
}

void drawUsbIcon(int16_t x0, int16_t y0) {
  // tridente USB: conector central, haste e dois galhos com pontas
  display.fillRect(x0 + 4, y0 + 1, 3, 3, SSD1306_WHITE);
  display.drawFastVLine(x0 + 5, y0 + 4, 7, SSD1306_WHITE);
  display.drawLine(x0 + 5, y0 + 7, x0 + 2, y0 + 5, SSD1306_WHITE);
  display.fillRect(x0, y0 + 3, 3, 3, SSD1306_WHITE);
  display.drawLine(x0 + 5, y0 + 7, x0 + 8, y0 + 5, SSD1306_WHITE);
  display.fillRect(x0 + 8, y0 + 3, 3, 3, SSD1306_WHITE);
}

bool useWifiIcon() {
  if (!wifiConnected) return false;
  if (lastTransport == T_USB) return false;
  return true;
}

void drawTransportIcon() {
  int16_t x0 = SCREEN_WIDTH - 13;
  if (useWifiIcon()) {
    // força do sinal em %, à esquerda do ícone (100% em -50dBm, 0% em -100dBm)
    long rssi = WiFi.RSSI();
    long quality = rssi <= -100 ? 0 : rssi >= -50 ? 100 : 2 * (rssi + 100);
    char rssiText[6];
    snprintf(rssiText, sizeof(rssiText), "%ld%%", (long)quality);
    display.setCursor((int16_t)(113 - (int16_t)strlen(rssiText) * 6), 3);
    display.print(rssiText);
    drawWifiIcon(x0, 1);
  } else {
    drawUsbIcon(x0, 1);
  }
}

// ------------------------------------------------------------- mascote

void drawMascot(int16_t x, int16_t y, uint8_t face, bool blink) {
  if (face == 4) {
    // Claude: antena vira o starburst de raios da marca
    static const int8_t rays[8][2] = {{0, -4}, {3, -3}, {4, 0}, {3, 3}, {0, 4}, {-3, 3}, {-4, 0}, {-3, -3}};
    for (uint8_t i = 0; i < 8; ++i) {
      display.drawLine(x + 14, y + 3, x + 14 + rays[i][0], y + 3 + rays[i][1], SSD1306_WHITE);
    }
    display.fillCircle(x + 14, y + 3, 1, SSD1306_WHITE);
  } else {
    display.drawLine(x + 14, y + 4, x + 14, y + 8, SSD1306_WHITE);
    display.fillCircle(x + 14, y + 2, 2, SSD1306_WHITE);
    display.drawPixel(x + 13, y + 1, SSD1306_BLACK);  // brilho na bolinha
  }
  display.drawRoundRect(x + 2, y + 8, 26, 20, 7, SSD1306_WHITE);
  display.fillRect(x, y + 14, 2, 7, SSD1306_WHITE);
  display.fillRect(x + 28, y + 14, 2, 7, SSD1306_WHITE);
  display.drawFastHLine(x + 6, y + 29, 6, SSD1306_WHITE);   // pezinhos
  display.drawFastHLine(x + 18, y + 29, 6, SSD1306_WHITE);

  int16_t eyeL = x + 9;
  int16_t eyeR = x + 21;
  int16_t eyeY = y + 15;

  if (blink && face != 3) {  // oculos escuros do Codex nao piscam
    display.drawFastHLine(eyeL - 2, eyeY, 5, SSD1306_WHITE);
    display.drawFastHLine(eyeR - 2, eyeY, 5, SSD1306_WHITE);
  } else {
    switch (face) {
      case 1:
        display.drawCircle(eyeL, eyeY + 2, 3, SSD1306_WHITE);
        display.drawCircle(eyeR, eyeY + 2, 3, SSD1306_WHITE);
        display.fillRect(eyeL - 4, eyeY + 2, 8, 3, SSD1306_BLACK);
        display.fillRect(eyeR - 4, eyeY + 2, 8, 3, SSD1306_BLACK);
        break;
      case 2: // OpenCode - olhinhos quadrados de terminal + ">" na testa
        display.fillRect(eyeL - 2, eyeY - 2, 5, 5, SSD1306_WHITE);
        display.fillRect(eyeR - 2, eyeY - 2, 5, 5, SSD1306_WHITE);
        display.drawPixel(eyeL - 1, eyeY - 1, SSD1306_BLACK);
        display.drawPixel(eyeR - 1, eyeY - 1, SSD1306_BLACK);
        display.drawLine(x + 12, y + 10, x + 15, y + 12, SSD1306_WHITE);
        display.drawLine(x + 15, y + 12, x + 12, y + 14, SSD1306_WHITE);
        break;
      case 3: // Codex - oculos escuros descolados
        display.fillRect(x + 4, eyeY - 3, 22, 7, SSD1306_WHITE);
        display.fillRect(eyeL - 3, eyeY - 2, 6, 5, SSD1306_BLACK);
        display.fillRect(eyeR - 3, eyeY - 2, 6, 5, SSD1306_BLACK);
        display.drawPixel(eyeL - 2, eyeY - 1, SSD1306_WHITE);
        display.drawPixel(eyeR - 2, eyeY - 1, SSD1306_WHITE);
        break;
      case 4: // Claude - olhinhos estrela brilhantes
        for (uint8_t e = 0; e < 2; ++e) {
          int16_t ex = e ? eyeR : eyeL;
          display.drawCircle(ex, eyeY, 3, SSD1306_WHITE);
          display.fillCircle(ex, eyeY, 1, SSD1306_WHITE);
          display.drawPixel(ex, eyeY - 4, SSD1306_WHITE);
          display.drawPixel(ex, eyeY + 4, SSD1306_WHITE);
          display.drawPixel(ex - 4, eyeY, SSD1306_WHITE);
          display.drawPixel(ex + 4, eyeY, SSD1306_WHITE);
        }
        break;
      case 5: // triste - olhos semicerrados olhando pra baixo
        display.fillCircle(eyeL, eyeY, 3, SSD1306_WHITE);
        display.fillCircle(eyeR, eyeY, 3, SSD1306_WHITE);
        display.fillRect(eyeL - 4, eyeY - 4, 8, 3, SSD1306_BLACK);
        display.fillRect(eyeR - 4, eyeY - 4, 8, 3, SSD1306_BLACK);
        break;
      case 6: // preocupado - olhinhos + sobrancelhas inclinadas
        display.fillCircle(eyeL, eyeY, 2, SSD1306_WHITE);
        display.fillCircle(eyeR, eyeY, 2, SSD1306_WHITE);
        display.drawLine(x + 7, y + 10, x + 12, y + 12, SSD1306_WHITE);
        display.drawLine(x + 23, y + 10, x + 18, y + 12, SSD1306_WHITE);
        break;
      case 7: // panico - olhos arregalados + gota de suor
        display.fillCircle(eyeL, eyeY, 4, SSD1306_WHITE);
        display.fillCircle(eyeR, eyeY, 4, SSD1306_WHITE);
        display.fillCircle(eyeL, eyeY, 1, SSD1306_BLACK);
        display.fillCircle(eyeR, eyeY, 1, SSD1306_BLACK);
        display.drawPixel(x + 31, y + 11, SSD1306_WHITE);
        display.drawPixel(x + 31, y + 12, SSD1306_WHITE);
        display.drawPixel(x + 30, y + 13, SSD1306_WHITE);
        display.drawPixel(x + 32, y + 13, SSD1306_WHITE);
        break;
      case 8: // dormindo - olhos fechados, curvinhos pra baixo
        for (int8_t dx = -3; dx <= 3; ++dx) {
          int8_t dy = (dx == -3 || dx == 3) ? 0 : 1;
          display.drawPixel(eyeL + dx, eyeY + dy, SSD1306_WHITE);
          display.drawPixel(eyeR + dx, eyeY + dy, SSD1306_WHITE);
        }
        break;
      default:
        display.fillCircle(eyeL, eyeY, 2, SSD1306_WHITE);
        display.fillCircle(eyeR, eyeY, 2, SSD1306_WHITE);
        break;
    }
  }

  int16_t mouthY = y + 23;
  switch (face) {
    case 1:
      display.drawCircle(x + 15, mouthY - 2, 5, SSD1306_WHITE);
      display.drawFastHLine(x + 10, mouthY - 2, 11, SSD1306_BLACK);
      display.drawFastHLine(x + 4, mouthY - 3, 4, SSD1306_WHITE);   // bochechas rosadas
      display.drawFastHLine(x + 22, mouthY - 3, 4, SSD1306_WHITE);
      break;
    case 2: // OpenCode - boquinha quadrada ("o" de terminal)
      display.drawRect(x + 13, mouthY - 3, 5, 5, SSD1306_WHITE);
      display.fillCircle(x + 15, mouthY - 1, 1, SSD1306_WHITE);
      break;
    case 3:
      display.drawFastHLine(x + 11, mouthY, 8, SSD1306_WHITE);
      display.drawPixel(x + 20, mouthY - 1, SSD1306_WHITE);
      break;
    case 4:
      display.drawCircle(x + 15, mouthY - 2, 5, SSD1306_WHITE);
      display.drawFastHLine(x + 10, mouthY - 2, 11, SSD1306_BLACK);
      display.drawFastHLine(x + 11, mouthY, 9, SSD1306_WHITE);
      display.drawFastHLine(x + 4, mouthY - 3, 4, SSD1306_WHITE);   // bochechas rosadas
      display.drawFastHLine(x + 22, mouthY - 3, 4, SSD1306_WHITE);
      break;
    case 5: // boca virada pra baixo
      display.drawCircle(x + 15, mouthY, 5, SSD1306_WHITE);
      display.fillRect(x + 10, mouthY, 11, 6, SSD1306_BLACK);
      break;
    case 6: // boca tremida
      display.drawPixel(x + 11, mouthY, SSD1306_WHITE);
      display.drawPixel(x + 12, mouthY - 1, SSD1306_WHITE);
      display.drawPixel(x + 13, mouthY, SSD1306_WHITE);
      display.drawPixel(x + 14, mouthY + 1, SSD1306_WHITE);
      display.drawPixel(x + 15, mouthY, SSD1306_WHITE);
      display.drawPixel(x + 16, mouthY - 1, SSD1306_WHITE);
      display.drawPixel(x + 17, mouthY, SSD1306_WHITE);
      break;
    case 7: // boca escancarada
      display.fillRect(x + 12, mouthY - 2, 7, 4, SSD1306_WHITE);
      break;
    case 8: // dormindo - boquinha em "o"
      display.fillCircle(x + 15, mouthY - 1, 2, SSD1306_WHITE);
      break;
    default:
      display.drawFastHLine(x + 11, mouthY, 9, SSD1306_WHITE);
      break;
  }
}

void drawDots(int16_t cx, int16_t y, uint8_t total, uint8_t active) {
  if (total == 0) return;
  int16_t spacing = 8;
  int16_t w = (total - 1) * spacing;
  int16_t x0 = cx - w / 2;
  for (uint8_t i = 0; i < total; i++) {
    if (i == active) {
      display.fillCircle(x0 + i * spacing, y, 2, SSD1306_WHITE);
    } else {
      display.drawCircle(x0 + i * spacing, y, 2, SSD1306_WHITE);
    }
  }
}

// pontinhos pulando sob o mascote = CLI trabalhando (payload "active")
void drawWorkingDots(int16_t cx, int16_t y) {
  uint8_t frame = (uint8_t)((millis() / 350) % 3);
  for (uint8_t i = 0; i < 3; ++i) {
    int16_t dx = cx + ((int16_t)i - 1) * 7;
    int16_t dy = y - (i == frame ? 2 : 0);
    display.fillCircle(dx, dy, 1, SSD1306_WHITE);
  }
}

// ------------------------------------------------------------- telas
// O painel é bicolor: linhas 0..15 amarelas, 16..63 azuis (fixo no hardware).
// Reserva a banda amarela para o cabeçalho; conteúdo fica só na área azul.

#define BLUE_TOP 16

void drawWaiting() {
  display.clearDisplay();
  bool sadNow = !wifiConnected || (hasData && (millis() - lastDataMs) >= STALE_MS);
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(44, 4);              // banda amarela
  display.print("Buddy AI");
  drawMascot(4, 18, sadNow ? 5 : (nightMode && !agentActive ? 8 : 1), blinking);  // área azul
  if (wifiConnected) {
    display.setCursor(44, 22);
    display.print("aguardando");
    display.setCursor(44, 34);
    display.print("agent...");
  } else {
    display.setCursor(44, 22);
    display.print("sem WiFi");
    display.setCursor(44, 34);
    display.print("agent no cabo?");
  }
  drawTransportIcon();
  drawDots(SCREEN_WIDTH / 2, 61, 1, 0);
  display.display();
}

void drawToolPage(uint8_t idx) {
  display.clearDisplay();
  const char* name;
  uint64_t total, today;
  uint8_t face;
  int8_t pct = -1;
  int8_t contextPct = -1;
  bool riskBeforeReset = false;
  int16_t etaHours = -1;

  if (idx == 0) {
    name = "TOTAL";
    total = grandTotal;
    today = grandToday;
    face = 1;
  } else {
    Tool& t = tools[idx - 1];
    name = t.name;
    total = t.total;
    today = t.today;
    pct = t.pct;
    contextPct = t.contextPct;
    riskBeforeReset = t.riskBeforeReset;
    etaHours = t.etaHours;
    if (strcmp(t.id, "codex") == 0) face = 3;
    else if (strcmp(t.id, "claude") == 0) face = 4;
    else if (strcmp(t.id, "opencode") == 0) face = 2;
    else face = 0;
  }

  // status tem prioridade sobre a identidade da pagina
  bool stale = (millis() - lastDataMs) >= STALE_MS;
  if (stale) {
    face = 5;
  } else if (pct >= 90) {
    face = 7;
  } else if (pct >= 80) {
    face = 6;
  } else if (nightMode && !agentActive) {
    face = 8;  // dormindo: noturno e sem CLI trabalhando
  }

  // banda amarela: contexto à esquerda, nome, RSSI à direita
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  if (idx > 0 && contextPct >= 0) {
    char ctx[8];
    snprintf(ctx, sizeof(ctx), "%d%%", contextPct);
    display.setCursor(2, 3);
    display.print(ctx);
  }
  display.setCursor(40, 3);
  display.print(name);

  drawMascot(2, 18, face, blinking);
  if (agentActive && !stale) drawWorkingDots(17, 52);

  display.setTextSize(2);
  display.setCursor(40, 20);
  char tokenText[16];
  fmtTokens(total, tokenText, sizeof(tokenText));
  display.print(tokenText);

  display.setTextSize(1);
  display.setCursor(40, 40);
  display.print("hoje ");
  fmtTokens(today, tokenText, sizeof(tokenText));
  display.print(tokenText);

  if (stale) {
    display.setCursor(40, 52);
    display.print("agent off?");
    drawDots(SCREEN_WIDTH / 2, 60, toolCount + 1 + (modelCount ? 1 : 0), pageIndex);
  } else if (pct >= 0) {
    int16_t bx = 40, by = 54, bw = 30, bh = 6;
    display.drawRect(bx, by, bw, bh, SSD1306_WHITE);
    int16_t fw = (int16_t)((int32_t)(bw - 2) * pct / 100);
    if (pct > 0 && fw < 1) fw = 1;
    if (fw > bw - 2) fw = bw - 2;
    if (fw > 0) display.fillRect(bx + 1, by + 1, fw, bh - 2, SSD1306_WHITE);
    char status[16];
    uint32_t nowEpoch = (uint32_t)time(nullptr);
    uint32_t remaining = (tools[idx - 1].resetAt > nowEpoch && nowEpoch > 1700000000UL)
        ? tools[idx - 1].resetAt - nowEpoch : 0;
    char resetLabel[5] = "";
    if (remaining >= 86400) snprintf(resetLabel, sizeof(resetLabel), "%ud", (unsigned)((remaining + 86399) / 86400));
    else if (remaining >= 3600) snprintf(resetLabel, sizeof(resetLabel), "%uh", (unsigned)((remaining + 3599) / 3600));
    else if (remaining > 0) snprintf(resetLabel, sizeof(resetLabel), "%um", (unsigned)((remaining + 59) / 60));
    char projection[7] = "";
    if (etaHours >= 0) snprintf(projection, sizeof(projection), " ~%dh", (int)etaHours);
    snprintf(status, sizeof(status), "%s%d%%%s%s%s%s", tools[idx - 1].window,
             pct, resetLabel[0] ? " " : "", resetLabel,
             riskBeforeReset ? " !" : "", projection);
    display.setCursor(74, 55);
    display.print(status);
  } else {
    if (idx > 0 && tools[idx - 1].project[0]) {
      char proj[13];
      strlcpy(proj, tools[idx - 1].project, sizeof(proj));
      display.setCursor(40, 52);
      display.print(proj);
    }
    drawDots(SCREEN_WIDTH / 2, 60, toolCount + 1 + (modelCount ? 1 : 0), pageIndex);
  }

  drawTransportIcon();
  display.display();
}

void drawModelPage() {
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 2);               // banda amarela
  display.print(F("MODELOS HOJE"));
  for (uint8_t i = 0; i < 3; ++i) {
    if (i >= modelCount) continue;
    ModelSummary& m = models[i];
    int16_t y = BLUE_TOP + i * 15;       // zona azul: 16, 31, 46
    char toolMark = m.tool[0] ? (char)toupper(m.tool[0]) : '?';
    char tokenText[12];
    fmtTokens(m.out, tokenText, sizeof(tokenText));
    char label[14];
    snprintf(label, sizeof(label), "%c %.10s", toolMark, m.model);
    display.setCursor(0, y);
    display.print(label);
    int16_t tx = (int16_t)(110 - (int16_t)strlen(tokenText) * 6);
    display.setCursor(tx, y);
    display.print(tokenText);

    display.drawRect(0, y + 8, 96, 6, SSD1306_WHITE);
    if (m.share > 0) {
      int16_t fw = (int16_t)((int32_t)94 * m.share / 100);
      if (fw < 1) fw = 1;
      display.fillRect(1, y + 9, fw, 4, SSD1306_WHITE);
    }
    char pctText[5];
    snprintf(pctText, sizeof(pctText), "%d%%", m.share);
    display.setCursor(104, y + 8);
    display.print(pctText);
  }
  if (modelCount == 0) {
    display.setCursor(0, 24);
    display.print(F("sem uso hoje"));
  }
  drawDots(SCREEN_WIDTH / 2, 61, toolCount + 2, toolCount + 1);
  drawTransportIcon();
  display.display();
}

// ------------------------------------------------------------- alertas UI

const char* toolLabel(const char* id) {
  if (strcmp(id, "codex") == 0) return "Codex";
  if (strcmp(id, "claude") == 0) return "Claude";
  if (strcmp(id, "opencode") == 0) return "OpenCode";
  if (strcmp(id, "chatgpt") == 0) return "ChatGPT";
  return "?";
}

uint32_t alertKey(const PendingAlert& a) {
  uint32_t h = 2166136261UL;
  auto add = [&h](uint8_t b) { h = (h ^ b) * 16777619UL; };
  add((uint8_t)(a.ts)); add((uint8_t)(a.ts >> 8)); add((uint8_t)(a.ts >> 16)); add((uint8_t)(a.ts >> 24));
  for (const char* p = a.kind; *p; ++p) add((uint8_t)*p);
  for (const char* p = a.tool; *p; ++p) add((uint8_t)*p);
  add(a.band); add(a.pct);
  return h ? h : 1;
}

void enqueueAlert(JsonObject a) {
  PendingAlert item = {};
  strlcpy(item.kind, a["k"] | "", sizeof(item.kind));
  strlcpy(item.tool, a["tool"] | "", sizeof(item.tool));
  strlcpy(item.src, a["src"] | "cli", sizeof(item.src));
  item.band = a["band"] | 0;
  item.pct = a["pct"] | 0;
  item.ts = a["ts"] | (uint32_t)0;

  uint32_t key = alertKey(item);
  for (uint8_t i = 0; i < SEEN_ALERT_KEYS; ++i) {
    if (seenAlertKeys[i] == key) return;
  }
  seenAlertKeys[seenAlertIndex] = key;
  seenAlertIndex = (seenAlertIndex + 1) % SEEN_ALERT_KEYS;

  if (alertCount >= ALERT_QUEUE_SIZE) {
    Serial.println(F("fila de alertas cheia; alerta descartado"));
    return;
  }
  uint8_t tail = (alertHead + alertCount) % ALERT_QUEUE_SIZE;
  alertQueue[tail] = item;
  ++alertCount;
}

void showAlert(const PendingAlert& a) {
  const char* k = a.kind;
  const char* tool = toolLabel(a.tool);
  popupActive = true;
  popupEndMs = millis() + 6000;

  if (strcmp(k, "exhausted") == 0) {
    popupFace = 7;
    snprintf(popupL1, sizeof(popupL1), "%s limite!", tool);
    snprintf(popupL2, sizeof(popupL2), "uso bloqueado");
    startBeep(BP_LIMIT100);
  } else if (strcmp(k, "limit") == 0) {
    int band = a.band;
    int p = a.pct;
    popupFace = band >= 90 ? 7 : 6;
    snprintf(popupL1, sizeof(popupL1), "%s %d%%!", tool, p);
    snprintf(popupL2, sizeof(popupL2), "limite %d%%", band);
    if (band >= 100) {
      startBeep(BP_LIMIT100);
    } else if (band >= 90) {
      startBeep(BP_LIMIT90);
    } else {
      startBeep(BP_LIMIT80);
    }
  } else if (strcmp(k, "done") == 0) {
    popupFace = 1;
    snprintf(popupL1, sizeof(popupL1), "%s terminou!", tool);
    snprintf(popupL2, sizeof(popupL2), "tarefa pronta (%s)", a.src);
    startBeep(BP_DONE);
  } else if (strcmp(k, "context") == 0) {
    popupFace = a.pct >= 95 ? 7 : 6;
    snprintf(popupL1, sizeof(popupL1), "%s ctx alto", tool);
    snprintf(popupL2, sizeof(popupL2), "contexto %d%%", a.pct);
    if (a.pct >= 95) startBeep(BP_LIMIT90);
    else startBeep(BP_LIMIT80);
  } else if (strcmp(k, "loop") == 0) {
    popupFace = 7;
    snprintf(popupL1, sizeof(popupL1), "%s loop?!", tool);
    snprintf(popupL2, sizeof(popupL2), "muitos tokens/min");
    startBeep(BP_LIMIT90);
  } else if (strcmp(k, "budget") == 0) {
    popupFace = a.band >= 100 ? 7 : 6;
    snprintf(popupL1, sizeof(popupL1), "%s %d%% $", tool, a.pct);
    snprintf(popupL2, sizeof(popupL2), "orcamento do dia");
    if (a.band >= 100) startBeep(BP_LIMIT90);
    else startBeep(BP_LIMIT80);
  } else {
    popupFace = 2;
    snprintf(popupL1, sizeof(popupL1), "%s precisa", tool);
    snprintf(popupL2, sizeof(popupL2), "de voce! (%s)", a.src);
    startBeep(BP_ATTENTION);
  }
  displayDirty = true;
  Serial.printf("alerta: %s | %s\n", k, popupL1);
}

void tickAlerts() {
  if (popupActive && (int32_t)(millis() - popupEndMs) >= 0) {
    popupActive = false;
    displayDirty = true;
  }
  if (!popupActive && alertCount > 0) {
    PendingAlert next = alertQueue[alertHead];
    alertHead = (alertHead + 1) % ALERT_QUEUE_SIZE;
    --alertCount;
    showAlert(next);
  }
}

void drawPopup() {
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  // banda amarela: título do popup
  int16_t w1 = (int16_t)strlen(popupL1) * 6;
  display.setCursor((SCREEN_WIDTH - w1) / 2, 4);
  display.print(popupL1);
  drawMascot(49, 18, popupFace, blinking);   // zona azul
  int16_t w2 = (int16_t)strlen(popupL2) * 6;
  display.setCursor((SCREEN_WIDTH - w2) / 2, 54);
  display.print(popupL2);
  display.display();
}

void redraw() {
  if (popupActive) {
    drawPopup();
  } else if (!hasData) {
    drawWaiting();
  } else {
    if (modelCount > 0 && pageIndex == toolCount + 1) drawModelPage();
    else drawToolPage(pageIndex);
  }
}

// ------------------------------------------------------------- dados

void applyDocument(JsonDocument& doc, Transport origin) {
  const char* cmd = doc["cmd"] | "";
  if (strcmp(cmd, "data") != 0) return;

  toolCount = 0;
  modelCount = 0;
  grandTotal = doc["total"] | 0ULL;
  grandToday = doc["today"] | 0ULL;

  JsonArray arr = doc["tools"].as<JsonArray>();
  for (JsonObject o : arr) {
    if (toolCount >= MAX_TOOLS) break;
    Tool& t = tools[toolCount];
    strlcpy(t.id, o["id"] | "", sizeof(t.id));
    strlcpy(t.name, o["name"] | "", sizeof(t.name));
    t.total = o["total"] | 0ULL;
    t.today = o["today"] | 0ULL;
    int p = o["pct"] | -1;
    if (p > 100) p = 100;
    if (p < -1) p = -1;
    t.pct = (int8_t)p;
    int cp = o["contextPct"] | -1;
    if (cp > 100) cp = 100;
    if (cp < -1) cp = -1;
    t.contextPct = (int8_t)cp;
    t.etaHours = o["etaHours"] | -1;
    t.riskBeforeReset = o["riskBeforeReset"] | false;
    strlcpy(t.contextSource, o["contextSource"] | "", sizeof(t.contextSource));
    t.resetAt = o["resetAt"] | (uint32_t)0;
    strlcpy(t.window, o["window"] | "", sizeof(t.window));
    strlcpy(t.project, o["project"] | "", sizeof(t.project));
    toolCount++;
  }

  JsonArray modelArr = doc["models"].as<JsonArray>();
  for (JsonObject o : modelArr) {
    if (modelCount >= 3) break;
    ModelSummary& m = models[modelCount++];
    strlcpy(m.tool, o["tool"] | "", sizeof(m.tool));
    const char* nm = o["short"] | "";
    if (!strlen(nm)) nm = o["model"] | "";
    strlcpy(m.model, nm, sizeof(m.model));
    m.tokens = o["tokens"] | 0ULL;
    m.out = o["output"] | 0ULL;
    m.share = o["share"] | 0;
    m.cache = o["cache"] | 0ULL;
    m.cost = o["cost"] | 0.0f;
  }

  JsonArray alerts = doc["alerts"].as<JsonArray>();
  for (JsonObject a : alerts) {
    enqueueAlert(a);
  }

  agentActive = doc["active"] | false;
  strlcpy(agentActiveTool, doc["activeTool"] | "", sizeof(agentActiveTool));

  bool night = doc["night"] | false;
  if (night != nightMode) {
    nightMode = night;
    applyNightContrast();
    displayDirty = true;
    Serial.println(night ? F("modo noturno: som limitado, display escuro")
                         : F("modo noturno encerrado"));
  }

  uint8_t pageCount = toolCount + 1 + (modelCount ? 1 : 0);
  if (!hasData || pageIndex >= pageCount) {
    if (pageIndex >= pageCount) pageIndex = 0;
    pageStartMs = millis();
  }

  // uma CLI comecou a trabalhar: salta na hora pra pagina dela (rotacao volta depois)
  if (agentActive && agentActiveTool[0] && strcmp(agentActiveTool, lastActiveTool) != 0) {
    for (uint8_t i = 0; i < toolCount; ++i) {
      if (strcmp(tools[i].id, agentActiveTool) == 0) {
        pageIndex = i + 1;
        pageStartMs = millis();
        break;
      }
    }
  }
  strlcpy(lastActiveTool, agentActive ? agentActiveTool : "", sizeof(lastActiveTool));
  lastTransport = origin;
  hasData = true;
  lastDataMs = millis();
  displayDirty = true;
}

void applyPayload(const char* json, Transport origin) {
  JsonDocument doc;
  if (deserializeJson(doc, json)) return;
  applyDocument(doc, origin);
}

void handleSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      lineBuf[lineIdx] = '\0';
      if (lineIdx > 0) applyPayload(lineBuf, T_USB);
      lineIdx = 0;
    } else if (c != '\r') {
      if (lineIdx < LINE_MAX - 1) {
        lineBuf[lineIdx++] = c;
      } else {
        lineIdx = 0;
      }
    }
  }
}

// ------------------------------------------------------------- wifi

void startWifi() {
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.setSleepMode(WIFI_NONE_SLEEP);
  // reduz potencia de TX (13 dBm): menos pico de corrente no barramento USB,
  // evita derrubar adaptadores WiFi vizinhos
  system_phy_set_max_tpw(26);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < WIFI_TIMEOUT_MS) {
    delay(250);
    Serial.print('.');
  }
  Serial.println();

  wifiConnected = WiFi.status() == WL_CONNECTED;
  if (wifiConnected) {
    configTime(0, 0, "pool.ntp.org", "time.cloudflare.com");
    Serial.print(F("WiFi ok, IP: "));
    Serial.println(WiFi.localIP());
    udp.begin(8788);
  } else {
    Serial.println(F("WiFi falhou - modo serial ativo"));
  }
}

void listenUdp() {
  if (!wifiConnected) return;
  int n = udp.parsePacket();
  if (!n) return;
  char buf[64];
  int len = udp.read(buf, sizeof(buf) - 1);
  if (len <= 0) return;
  buf[len] = '\0';
  char host[16] = {0};
  int port = 0;
  if (sscanf(buf, "BUDDY %15s %d", host, &port) == 2 && port > 0) {
    if (strcmp(host, agentHost) != 0 || (uint16_t)port != agentPort) {
      strncpy(agentHost, host, sizeof(agentHost) - 1);
      agentHost[sizeof(agentHost) - 1] = '\0';
      agentPort = (uint16_t)port;
      nextPollMs = millis();
      Serial.printf("agent descoberto: %s:%u\n", agentHost, agentPort);
    }
  }
}

void pollAgent() {
  if (!wifiConnected) return;
  agentUrl = F("http://");
  agentUrl += agentHost;
  agentUrl += ':';
  agentUrl += agentPort;
  agentUrl += F("/data");
  HTTPClient http;
  if (!http.begin(wifiClient, agentUrl)) return;
  http.setTimeout(3000);
  int code = http.GET();
  if (code == 200) {
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream());
    if (!err) applyDocument(doc, T_WIFI);
    else Serial.printf("JSON do agent invalido: %s\n", err.c_str());
    Serial.println(F("agent ok"));
  } else if (code > 0) {
    Serial.printf("agent HTTP %d\n", code);
  } else {
    Serial.printf("agent inacessivel; HTTPClient=%d\n", code);
  }
  http.end();
}

// botao (D6 -> GND): curto troca de pagina, longo liga/desliga a soneca do som
void tickButton(uint32_t now) {
  bool low = digitalRead(BUDDY_BUTTON_PIN) == LOW;
  if (low && !btnPressed) {
    btnPressed = true;
    btnPressStartMs = now;
    btnLongDone = false;
    return;
  }
  if (btnPressed && low && !btnLongDone && now - btnPressStartMs >= 1000) {
    btnLongDone = true;
    bool snoozing = (int32_t)(now - beepSnoozeUntilMs) < 0;
    beepSnoozeUntilMs = snoozing ? 0 : now + 3600000UL;
    popupActive = true;
    popupEndMs = now + 3000;
    popupFace = 1;
    snprintf(popupL1, sizeof(popupL1), "%s", snoozing ? "som liberado" : "soneca som 1h");
    snprintf(popupL2, sizeof(popupL2), "%s", "(botao)");
    displayDirty = true;
    Serial.println(snoozing ? F("botao: soneca cancelada") : F("botao: soneca do som por 1h"));
    return;
  }
  if (!low && btnPressed) {
    btnPressed = false;
    if (!btnLongDone && hasData && now - btnPressStartMs >= 80) {
      pageIndex = (pageIndex + 1) % (toolCount + 1 + (modelCount ? 1 : 0));
      pageStartMs = now;
      displayDirty = true;
    }
  }
}

// ------------------------------------------------------------- main

void setup() {
  Serial.begin(SERIAL_BAUD);
  delay(100);
  agentUrl.reserve(48);

  // cabeadinho ligado invertido: SDA=D1(GPIO5), SCL=D2(GPIO4)
  Wire.begin(5, 4);

#if BUZZER_ENABLED
  pinMode(BUZZER_PIN, OUTPUT);
  digitalWrite(BUZZER_PIN, LOW);
#endif
  pinMode(BUDDY_BUTTON_PIN, INPUT_PULLUP);

  if (!display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR)) {
    Serial.println(F("{\"cmd\":\"oled_fail\"}"));
    for (;;) delay(1000);
  }

  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(16, 22);
  display.print("Buddy AI");
  display.setCursor(16, 38);
  display.print("conectando WiFi");
  display.display();

  startWifi();

  Serial.println(F("{\"cmd\":\"hello\"}"));
  pageStartMs = millis();
  nextBlinkMs = millis() + 2500;
  nextPollMs = millis();
  nextHeapLogMs = millis() + 60000;
}

void loop() {
  handleSerial();
  listenUdp();

  bool status = WiFi.status() == WL_CONNECTED;
  if (status != wifiConnected) {
    wifiConnected = status;
    displayDirty = true;
    if (wifiConnected) {
      nextPollMs = millis();
      udp.begin(8788);
      configTime(0, 0, "pool.ntp.org", "time.cloudflare.com");
    }
    Serial.println(wifiConnected ? F("WiFi reconectado") : F("WiFi caiu"));
  }

  uint32_t now = millis();

  if ((int32_t)(now - nextHeapLogMs) >= 0) {
    uint32_t freeHeap = ESP.getFreeHeap();
    if (freeHeap < minFreeHeap) minFreeHeap = freeHeap;
    Serial.printf("heap livre=%u minimo=%u maior_bloco=%u fragmentacao=%u%%\n",
                  (unsigned)freeHeap, (unsigned)minFreeHeap,
                  (unsigned)ESP.getMaxFreeBlockSize(),
                  (unsigned)ESP.getHeapFragmentation());
    nextHeapLogMs = now + 60000;
  }

  tickBeep();

  tickAlerts();

  if (wifiConnected && (int32_t)(now - nextPollMs) >= 0) {
    pollAgent();
    nextPollMs = now + POLL_MS;
  }

  if (now >= nextBlinkMs && !blinking) {
    blinking = true;
    blinkEndMs = now + 140;
    displayDirty = true;
  }
  if (blinking && now >= blinkEndMs) {
    blinking = false;
    nextBlinkMs = now + 2000 + random(1500);
    displayDirty = true;
  }

  if (agentActive && hasData && (int32_t)(now - nextWorkAnimMs) >= 0) {
    displayDirty = true;
    nextWorkAnimMs = now + 450;
  }

  tickButton(now);

  if (hasData && now - pageStartMs >= PAGE_MS) {
    pageIndex = (pageIndex + 1) % (toolCount + 1 + (modelCount ? 1 : 0));
    pageStartMs = now;
    displayDirty = true;
  }

  if (displayDirty) {
    redraw();
    displayDirty = false;
  }

  yield();
}
