# Buddy AI

Mascote no ESP8266 (OLED SSD1306 128x64 I2C) que mostra, rotacionando, os tokens gastos com IAs instaladas no PC: **Codex**, **Claude Code** e **OpenCode**.

```
┌────────────────────────────┐
│  ( mascote )   Codex       │
│   (^_^)/       627.1M      │
│               hoje 0       │
│            · ● · ·         │
└────────────────────────────┘
```

- Página inicial: **TOTAL** (soma de todas as IAs)
- Depois, uma página por CLI instalado (só aparece quem estiver instalado)
- Tokens de **hoje** aparecem junto do total
- **Ícone de WiFi** no canto quando os dados vêm pela rede; **ícone de USB** quando vêm pelo cabo (ou sem WiFi)
- **Força do WiFi em %** ao lado do ícone de WiFi, à direita da banda amarela (`100%` em -50 dBm, `0%` em -100 dBm — conversão 2×(dBm+100)) — abaixo de **40%** (-70 dBm) vale preferir o cabo

### Caretas do mascote

| Careta | Quando aparece |
|---|---|
| 😊 feliz (olhos arco + bochechas) | página TOTAL / tarefa terminou / boot |
| 😎 descolado (óculos escuros, não pisca) | página do **Codex** |
| ✨ estrela (olhinhos brilhantes + antena starburst) | página do **Claude** |
| ⬜ quadrado de terminal (olhinhos quadrados + `>` na testa) | página do **OpenCode** |
| 😲 uau (popup de atenção) | alerta "precisa de você" |
| 😞 triste | agent parado, sem WiFi ou aguardando dados demais |
| 😟 preocupado | algum limite ≥ **80%** |
| 😱 pânico (+ gota de suor) | algum limite ≥ **90%** |
| 😴 dormindo (olhos fechados) | modo noturno e nenhuma CLI trabalhando |

Com alguma CLI trabalhando, pontinhos pulam sob o mascote e, quando um trabalho começa, a rotação salta para a página daquela ferramenta (depois volta ao giro normal).

O mascote é um robôzinho genérico (consistente para piscar, dormir e expressar status), com a **assinatura de cada marca** desenhada nele: os raios-raiz do Claude na antena, os olhinhos de terminal do OpenCode e os óculos escuros do Codex. Logos oficiais não funcionariam a 26 px monocromáticos — e não expressariam preocupação/pânico.

Regra: **status > identidade** — se houver aviso (limite/stale), a careta vira status; senão, cada página mantém sua personalidade. O pisca é animação, sempre.

### Barra de limite

Páginas com limite conhecido mostram barra de progresso + % no rodapé. No Codex,
o agente escolhe a janela oficial mais consumida entre as informadas nos logs
(por exemplo, 5 horas ou 7 dias); o percentual não representa necessariamente
uma cota diária. Para Claude e OpenCode, o percentual depende de um limite manual
em `agent/limits.json`, calculado sobre o uso móvel dos últimos 7 dias. Não há
percentual oficial em tokens para Claude ou OpenCode; esses valores são metas
manuais, não a cota real do serviço. O OpenCode está configurado com uma meta
manual de 100 milhões de tokens por semana. O número de tokens de hoje continua
sendo exibido. A barra identifica a janela (`5h`/`7d`) e, quando o relógio do
ESP sincroniza pela rede, mostra o tempo restante até o reset oficial. Nos
limites manuais não há reset oficial: o valor exibido é quando o uso mais
antigo da janela móvel de 7 dias expira — é ele que alimenta a projeção de
horas e o sinal `!` de risco nessas ferramentas.

O payload também expõe `quotaUsed`/`quotaTotal` por ferramenta e o dashboard
mostra os dois números absolutos ("cota: 15.7M / ~87.4M (18%)"). No Codex o
consumido é somado dos logs dentro da janela oficial e o total é **estimado**
a partir do `used_percent` oficial (a conta não expõe o teto em tokens; os
planos free de Codex/Claude/OpenCode também não publicam total fixo em tokens
— são cotas variáveis em mensagens/créditos/requisições). Nas metas manuais,
`quotaTotal` é o valor de `limits.json` e `quotaUsed`, o uso de 7 dias.

### Buzzer (alertas sonoros)

| Pino | Uso |
|---|---|
| **D5 (GPIO14)** | buzzer **+** (já ligado aqui) |
| **GND** | buzzer **−** |

> Pinos evitados: D1/D2 (OLED), D3/D4/D8 (arranque do ESP8266).
>
> **Botão opcional**: push-button entre **D6 (GPIO12)** e **GND** (com
> `INPUT_PULLUP` interno). Toque curto troca de página; segurar por ≥1s liga a
> soneca local do som por 1h (repetir libera). Sem botão ligado, o firmware lê
> nível alto constante e nada muda.
> A ligação direta é indicada apenas para um piezo compatível com 3,3 V e dentro
> da corrente de I/O do ESP8266 (máximo especificado de 12 mA). Para buzzer ativo,
> magnético ou sem especificação clara, use um transistor como driver.

| Evento | Som |
|---|---|
| Limite ≥ 80% | 2 bipes de 880Hz |
| Limite ≥ 90% | 3 bipes rápidos |
| Limite = 100% | alarme alternado |
| OpenCode informa limite de uso excedido | alarme alternado + pop-up |
| Loop detectado (≥ 3M tokens/min sustentados) | 3 bipes rápidos + pop-up |
| Orçamento diário em $ ≥ 80% / 100% | 2 bipes / 3 bipes rápidos + pop-up |
| Agente terminou tarefa | chime ascendente |
| Claude precisa de você (hook `Notification`) | 3 bipes duplos |
| Claude terminou de responder (hook `Stop`) | chime |

Alertas aparecem como **pop-up** na tela (~6s) com a careta de status.
O som pode ser desativado em `firmware/buddy/config.h` com `BUZZER_ENABLED 0`.
O exemplo de configuração mantém os alertas habilitados por padrão.

### Modo noturno e dashboard

Entre **23h e 7h** (`NIGHT_START`/`NIGHT_END` no agente) o payload marca
`night: true` e o firmware escurece o OLED (`setContrast`) e silencia os bipes
não críticos (atenção, conclusão, contexto, limite < 90%). Bipes de limite
≥ 90% e cota excedida continuam audíveis — por isso o ESP usa os dados do
agente, não o relógio próprio, para decidir.

O agente também serve um **dashboard web** em `http://<ip-do-pc>:8000/`
(`agent/dashboard.html`): cartões por CLI com total/hoje/limite/contexto
(sujeito à sessão mais recente: projeto e id curto), custo do dia e
tokens/min, gráfico de barras empilhadas (7 ou 30 dias, via seletor) e tabela
de modelos do dia (tokens, saída, cache, custo). Os cartões atualizam mesmo
se o histórico falhar (com aviso na tela) e tudo refresca a cada 15s. Botões
de **soneca (1h)**, **noite manual** e **dispensar alertas** chamam o
`POST /control` do agente.

### Notificações do browser (Claude/ChatGPT)

A extensão `extension/firefox/` avisa o Buddy quando **claude.ai** ou
**chatgpt.com** terminam de responder, mesmo sem CLI envolvido. O content
script detecta a transição stop→send e dispara `POST /alert` no agente
(só quando a aba está em segundo plano — `NOTIFY_ONLY_WHEN_TAB_HIDDEN`
em `extension/firefox/content.js`).

Instalação temporária (Firefox não assinado):

1. abre `about:debugging#/runtime/this-firefox`
2. **Load Temporary Add-on…** e escolha `extension/firefox/manifest.json`

Permanente: `web-ext sign` (account Mozilla) ou colocar `xpinstall.signatures.required false` no Firefox Developer/Nightly.

Versão para Chromium (Chrome/Edge/Brave) em `extension/chrome/` (Manifest V3):
`chrome://extensions` → modo desenvolvedor → "Carregar sem compactação" na
pasta `extension/chrome`. O token opcional vai na constante `BUDDY_TOKEN` do
`bg.js` de cada versão.

A origem do alerta vai no campo `src` do `POST /alert` (`cli` para os hooks
do Claude Code, `web` para a extensão — padrão `cli`) e aparece no pop-up
do display: "tarefa pronta (cli)" ou "(web)".

Discos de teste diretos no agente (mesma rota usada pela extensão):

```bash
curl -X POST http://127.0.0.1:8000/alert -H 'Content-Type: application/json' \
  -d '{"k":"done","tool":"chatgpt"}'
```

O `POST /alert` aceita (opcionalmente) um token de autenticação: crie
`agent/.buddy_token` (ignorado pelo git) ou defina a env `BUDDY_TOKEN` e os
clientes passam a precisar enviar `Authorization: Bearer <token>` (ou o header
`X-Buddy-Token: <token>`). Sem token configurado, o endpoint segue aberto para
compatibilidade — inclusive a extensão, que tem a constante `BUDDY_TOKEN` em
`extension/firefox/bg.js` para receber o mesmo valor. `GET /ping` responde
`{"ok":true}` e serve de healthcheck para a extensão descobrir o agente.

### Contexto, projeção e histórico

Cada página de ferramenta também mostra o percentual estimado da janela de
contexto ativa. Codex fornece a janela diretamente nos logs; Claude Code e
OpenCode usam o último uso de tokens observado dividido pelo limite de contexto
do catálogo local do OpenCode. Nesses dois casos é uma estimativa da última
requisição, não uma medição garantida da sessão inteira. Em 90% o agente envia
um alerta visual e sonoro (rearma abaixo de 80%). O contexto é calculado sobre
a **sessão mais recente** de cada ferramenta, e o payload inclui o nome do
projeto (`project`/`cwd`) e o id curto da sessão (`session`) dessa requisição —
o firmware mostra o projeto na página sem barra de limite, e o dashboard nos
cartões.

A linha da cota mantém separado o uso atual, a janela até reset, uma projeção
de horas (`~Nh`) e `!` quando a taxa observada indica risco de atingir o limite
antes do reset. A projeção usa **regressão linear** sobre as amostras de 5min
da janela atual, ajustada pela **sazonalidade por hora do dia** observada nas
amostras dos últimos 7 dias (de madrugada o relógio anda mais devagar). Ela só
aparece após amostras suficientes e não é uma garantia de consumo futuro.

Quando há dados de uso no dia, uma página rotativa lista até três
combinações de ferramenta/modelo com **tokens de saída** (sem cache/input),
a **% de participação no uso do dia** com barra, e o nome curto do modelo
(sem o prefixo do próprio tool: "claude-sonnet-4-5" → "sonnet-4-5").
Cache e custo seguem disponíveis no endpoint `GET /history` (aceita
`?days=N`, até 30). O custo do
OpenCode é o informado pela própria CLI; para Codex e Claude é uma estimativa
pelo catálogo local de modelos (`~/.cache/opencode/models.json`, em USD por
1M de tokens, ignorando tiers de contexto). Sem preço no catálogo, o custo
fica zero. O histórico é persistido em **`agent/.buddy_history.db`** (SQLite,
retenção de ~30 dias): os jsonl são ingeridos incrementalmente por offset e a
fatia do OpenCode é reconstruída do banco dele a cada ciclo.

### Loop, orçamento, controle e webhook

- **Anti-loop**: o agente mede os tokens/min de cada ferramenta (janela de
  ~10min sobre o total acumulado) e, acima de `LOOP_TPM` (3M tok/min, constante
  no topo do agente), dispara pop-up + bipes — com cooldown de 30min por
  ferramenta. Vale também durante a soneca.
- **Orçamento em $**: crie `agent/budgets.json` com limites diários em USD,
  ex.: `{"claude": 25.0, "codex": 20.0, "opencode": 10.0}`. Aos 80%/90%/100%
  do dia, o Buddy popupa e apita (uma vez por banda por dia). O custo usado é
  o real do OpenCode e o estimado do catálogo para Codex/Claude; o gasto do
  dia sai em `costToday`/`budgetPct` de cada ferramenta no payload.
- **Controle**: `POST /control` com `{"action":"snooze","minutes":60}`,
  `{"action":"unsnooze"}`, `{"action":"night","value":"on|off|auto"}` ou
  `{"action":"dismiss"}` (descarta alertas pendentes da fila). A soneca segura
  todos os alertas exceto cota esgotada e loop. Mesma autenticação por token
  do `/alert` — o dashboard tem os botões, mas com token configurado eles
  exigem credencial (use curl).
- **Webhook**: `agent/webhook.json` com `{"url": "..."}` (ou env
  `BUDDY_WEBHOOK_URL`) recebe um POST JSON dos alertas severos (cota
  esgotada/100%, loop, orçamento 100%). Para `ntfy.sh`, uma URL do tipo
  `https://ntfy.sh/<seu-topico>` recebe texto puro com título "Buddy".

## Hardware

| ESP8266MOD (NodeMCU) | SSD1306 I2C |
|---|---|
| 3V3 | VCC |
| GND | GND |
| **D1 (GPIO5)** | SDA |
| **D2 (GPIO4)** | SCL |

> Atenção: neste projeto o barramento é `Wire.begin(5, 4)` — SDA em D1 e SCL em D2
> (o inverso do padrão NodeMCU, é assim que o display está ligado aqui).
> Se você ligar do jeito padrão (SDA=D2, SCL=D1), troque para `Wire.begin(4, 5)` no firmware.

Endereço I2C: `0x3C`.

O painel deste projeto é o **SSD1306 bicolor** (16 linhas superiores amarelas,
resto azul — a divisão é física do painel). O firmware usa a banda amarela
(`BLUE_TOP 16` em `buddy.ino`) como faixa de cabeçalho: nome da página,
ícone de transporte e título dos pop-ups; todo o restante fica na zona azul.

## Como funciona

1. **Firmware** (`firmware/buddy/buddy.ino`) roda no ESP: conecta no WiFi, desenha o mascote e rotaciona as páginas (~5s cada).
2. **Agente** (`agent/buddy_agent.py`) roda no PC: detecta os CLIs instalados, lê os tokens dos logs locais de cada um e sirve em `http://<ip-do-pc>:8000/data`.
3. O ESP **busca** esse endereço a cada 10s (é cliente HTTP, não abre servidor).

Para o IP do PC não ser problema quando o DHCP mudar, o agente também faz **broadcast UDP** na porta 8788 (`BUDDY <ip> <porta>`) a cada 5s — o ESP escuta e se reencontra sozinho, sem reflashear.

O agente também:
- lê as janelas de **rate limit** do Codex (`primary`/`secondary`) e envia o
  percentual mais alto junto do horário de reset dessa janela
- detecta **atividade** dos CLIs (mtime dos logs) e dispara alerta "terminou" na transição ativo→parado
- detecta erros de limite excedido do OpenCode em `~/.local/share/opencode/log/opencode.log` e alerta a ferramenta
- expõe `POST /alert` usado pelos **hooks do Claude Code** (`Notification`/`Stop` em `~/.claude/settings.json`, backup `.bak-buddy`) — com token opcional (`agent/.buddy_token` ou env `BUDDY_TOKEN`)
- expõe `GET /ping` (healthcheck da extensão) e informa `active`/`activeTool` no payload (o firmware usa para animar o mascote e saltar para a página da CLI que começou a trabalhar)
- estima o percentual do contexto, projeta o tempo até a cota e alerta quando o
  contexto da requisição chega a 90%
- expõe `GET /history` com agregados locais de tokens, cache e custo por dia,
  ferramenta e modelo (SQLite `.buddy_history.db`, retenção de 30d, `?days=N`)
- mede tokens/min por ferramenta (alerta de loop), custo do dia por ferramenta
  (alerta de orçamento em $ via `budgets.json`) e aceita controle via
  `POST /control` (soneca, noite manual, dispensar alertas); webhook opcional
  para alertas severos em `webhook.json`

> Porta 8000 de propósito: o firewalld desta máquina está em zona `drop`
> e só permite 8000/8001/5000/8080/8443 — a 8787 ficava bloqueada.
> Credenciais de WiFi ficam em `firmware/buddy/config.h` (fora do git).

Onde o agente lê os tokens:

| CLI | Fonte |
|---|---|
| Codex | `~/.codex/sessions/**/*.jsonl` (eventos `token_count`) |
| Claude Code | `~/.claude/projects/**/*.jsonl` (campo `usage` das respostas) |
| OpenCode | `~/.local/share/opencode/opencode.db` (tabela `message`) |

A coleta é incremental (estado em `agent/.buddy_state.json`) — após a primeira varredura, atualiza em ~0.2s.

## Uso

### 1. Firmware (já feito neste PC, mas para referência)

```bash
arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 firmware/buddy
arduino-cli upload -p /dev/ttyUSB0 --fqbn esp8266:esp8266:nodemcuv2 firmware/buddy
```

### 2. Agente

```bash
pip install -r agent/requirements.txt   # só pyserial (opcional, pro modo --serial)
python3 agent/buddy_agent.py            # servidor HTTP na porta 8000 + broadcast
python3 agent/buddy_agent.py --dry-run  # so imprime o payload
python3 agent/buddy_agent.py --serial   # em vez de so servir, empurra pelo cabo USB
```

Deixe o agente rodando como serviço do systemd (sobrevive a logout com linger):

```bash
mkdir -p ~/.config/systemd/user
cp agent/buddy-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now buddy-agent.service
loginctl enable-linger $USER    # roda mesmo sem sessao grafica ativa
```

Logs: `journalctl --user -u buddy-agent.service -f`.

No modo `--serial` o agente compacta o payload (`compact_for_serial`, sem
`contextSource`/`week`, que o firmware copia mas nao desenha) para caber no
buffer de linha de 4KB do ESP.

### Formato do payload (`GET /data`, JSON)

```json
{"cmd":"data","total":4734566502,"today":1040018,"tools":[{"id":"codex","name":"Codex","total":627178067,"today":0}, ...]}
```

No boot o ESP também manda `{"cmd":"hello"}` pela serial (debug). Enquanto o agente não responde, o display mostra `agent off?`.

## Ajustes finos

- Intervalo de atualização do display: `--interval 30` (padrão 15s)
- Frequência de busca do ESP: constante `POLL_MS` no firmware (padrão 10000ms)
- Tempo por página: constante `PAGE_MS` no firmware (padrão 4500ms)
- Endereço do OLED: `OLED_ADDR` no firmware (`0x3C` ou `0x3D`)
- WiFi/IP/porta do agent: `firmware/buddy/config.h` (broadcast UDP corrige o IP sozinho)
