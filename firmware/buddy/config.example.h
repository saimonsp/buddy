#pragma once

// Credenciais WiFi 2.4GHz (copie para config.h e ajuste)
#define WIFI_SSID "SEU_WIFI"
#define WIFI_PASS "SUA_SENHA"

// Agent no PC (o ESP busca esse endereco via HTTP)
#define AGENT_HOST "192.168.1.112"
#define AGENT_PORT 8000

// Intervalo de busca dos dados (ms)
#define POLL_MS 5000

// Tempo de cada pagina na rotacao (ms). Padrao: 5000
// #define PAGE_MS 5000

// Botao opcional (se existir): push-button entre D6 (GPIO12) e GND.
// Curto = proxima pagina; longo (>=1s) = soneca do som por 1h (repetir cancela).
#ifndef BUDDY_BUTTON_PIN
#define BUDDY_BUTTON_PIN 12
#endif

// Buzzer piezo: + em D5 (GPIO14), - em GND
// (D5 e D6 sao os pinos livres seguros: D1/D2 com OLED, D3/D4/D8 sao de boot)
#define BUZZER_PIN 14
// Defina como 0 para silenciar todos os alertas sonoros.
#define BUZZER_ENABLED 1
