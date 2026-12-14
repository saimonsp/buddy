#!/usr/bin/env python3
"""Buddy Agent - serve tokens de CLIs de IA instalados para o ESP8266 via HTTP.

O ESP busca http://<pc>:8787/data a cada poucos segundos.
Com --serial tambem empurra os dados pelo cabo USB (fallback).
"""

import argparse
import glob
import hmac
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STATE_PATH = Path(__file__).resolve().parent / ".buddy_state.json"
LIMITS_PATH = Path(__file__).resolve().parent / "limits.json"
TOKEN_PATH = Path(__file__).resolve().parent / ".buddy_token"
BUDGETS_PATH = Path(__file__).resolve().parent / "budgets.json"
WEBHOOK_PATH = Path(__file__).resolve().parent / "webhook.json"
HISTORY_DB_PATH = Path(__file__).resolve().parent / ".buddy_history.db"
# v3: histórico passa a viver em SQLite (.buddy_history.db) com retenção de ~30d;
# o bump força uma releitura única dos jsonl para povoar o banco.
HISTORY_VERSION = 3
HISTORY_DAYS = 30
HISTORY_RETENTION_DAYS = 31
LOOP_TPM = 3_000_000       # tokens/min sustentados (janela de 10min) = provável loop
LOOP_COOLDOWN_S = 1800     # no máximo um alerta de loop por ferramenta a cada 30min
DASHBOARD_PATH = Path(__file__).resolve().parent / "dashboard.html"
DEFAULT_PORT = 8000
BROADCAST_PORT = 8788
BAUD = 115200
REFRESH_INTERVAL = 15.0
NIGHT_START = 23  # janela noturna local: bipes não críticos silenciados e
NIGHT_END = 7     # display escurecido no ESP (payload["night"])

HOME = Path.home()
CODEX_DIR = HOME / ".codex" / "sessions"
CLAUDE_DIR = HOME / ".claude" / "projects"
OPENCODE_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"
OPENCODE_LOG = HOME / ".local" / "share" / "opencode" / "log" / "opencode.log"
MODEL_CATALOG = HOME / ".cache" / "opencode" / "models.json"

EMPTY_PAYLOAD = json.dumps({"cmd": "data", "total": 0, "today": 0, "tools": []}).encode()


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def detect_tools() -> dict:
    return {
        "codex": shutil.which("codex") is not None or CODEX_DIR.exists(),
        "claude": shutil.which("claude") is not None or CLAUDE_DIR.exists(),
        "opencode": shutil.which("opencode") is not None or OPENCODE_DB.exists(),
    }


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def load_limits() -> dict:
    """Limites semanais manuais (tokens/semana) por ferramenta - limits.json."""
    try:
        with open(LIMITS_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_token() -> str:
    """Token compartilhado do POST /alert (env BUDDY_TOKEN ou agent/.buddy_token).

    Sem token configurado o endpoint continua aberto (compatibilidade com
    hooks/extensão já instalados) — só passa a exigir credencial quando um
    token é definido.
    """
    env = os.environ.get("BUDDY_TOKEN", "").strip()
    if env:
        return env
    try:
        return TOKEN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def load_budgets() -> dict:
    """Orçamentos diários opcionais em USD por ferramenta (budgets.json).

    Formato: {"codex": 20.0, "claude": 25.0, "opencode": 10.0} = USD/dia.
    Ausente/vazio = sem alerta de orçamento.
    """
    try:
        with open(BUDGETS_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float)) and float(v) > 0}
    except (OSError, ValueError, TypeError):
        return {}


def load_webhook_url() -> str:
    """URL do webhook opcional (env BUDDY_WEBHOOK_URL ou webhook.json {"url": ...})."""
    env = os.environ.get("BUDDY_WEBHOOK_URL", "").strip()
    if env:
        return env
    try:
        with open(WEBHOOK_PATH) as f:
            data = json.load(f)
        return str(data.get("url") or "").strip() if isinstance(data, dict) else ""
    except (OSError, ValueError, TypeError):
        return ""


def today_start() -> datetime:
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)


def parse_iso(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------- codex

def scan_codex_file(path: Path) -> tuple[int, int]:
    day0 = today_start()
    last_total = 0
    total_before_today = 0
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if '"token_count"' not in line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = d.get("payload") or {}
            info = payload.get("info") or d.get("info") or {}
            t = (info.get("total_token_usage") or {}).get("total_tokens")
            if not t:
                continue
            ts = parse_iso(d.get("timestamp", ""))
            if ts is not None and ts < day0:
                total_before_today = t
            last_total = t
    today = max(0, last_total - total_before_today) if last_total else 0
    return last_total, today


def scan_codex(state: dict) -> tuple[int, int]:
    day = date.today().isoformat()
    files_state = state.setdefault("codex", {}).setdefault("files", {})
    if state.get("codex", {}).get("day") != day:
        files_state.clear()
        state["codex"]["day"] = day

    seen = set()
    for path in glob.glob(str(CODEX_DIR / "**" / "*.jsonl"), recursive=True):
        seen.add(path)
        st = os.stat(path)
        cached = files_state.get(path)
        if cached and cached.get("size") == st.st_size:
            continue
        total, today = scan_codex_file(Path(path))
        files_state[path] = {"size": st.st_size, "total": total, "today": today}

    for path in list(files_state):
        if path not in seen:
            del files_state[path]

    total = sum(v["total"] for v in files_state.values())
    today = sum(v["today"] for v in files_state.values())
    return total, today


# ---------------------------------------------------------------- claude

def scan_claude_file(path: Path) -> tuple[int, int, int, int]:
    day0 = today_start()
    week0 = datetime.now() - timedelta(days=7)
    total = 0
    today = 0
    week = 0
    week_reset = 0  # epoch em que o uso mais antigo da janela sai (antigo + 7d)
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") != "assistant":
                continue
            u = (d.get("message") or {}).get("usage") or {}
            n = (
                u.get("input_tokens", 0)
                + u.get("cache_creation_input_tokens", 0)
                + u.get("cache_read_input_tokens", 0)
                + u.get("output_tokens", 0)
            )
            if not n:
                continue
            total += n
            ts = parse_iso(d.get("timestamp", ""))
            if ts is not None and ts >= day0:
                today += n
            if ts is not None and ts >= week0:
                week += n
                reset = int((ts + timedelta(days=7)).timestamp())
                if not week_reset or reset < week_reset:
                    week_reset = reset
    return total, today, week, week_reset


def scan_claude(state: dict) -> tuple[int, int, int, int]:
    day = date.today().isoformat()
    files_state = state.setdefault("claude", {}).setdefault("files", {})
    if state.get("claude", {}).get("day") != day:
        files_state.clear()
        state["claude"]["day"] = day

    seen = set()
    for path in glob.glob(str(CLAUDE_DIR / "**" / "*.jsonl"), recursive=True):
        seen.add(path)
        st = os.stat(path)
        cached = files_state.get(path)
        # "weekReset" ausente = entrada de state antigo: relê uma vez para preencher
        if cached and cached.get("size") == st.st_size and "weekReset" in cached:
            continue
        total, today, week, week_reset = scan_claude_file(Path(path))
        files_state[path] = {"size": st.st_size, "total": total, "today": today, "week": week, "weekReset": week_reset}

    for path in list(files_state):
        if path not in seen:
            del files_state[path]

    total = sum(v["total"] for v in files_state.values())
    today = sum(v["today"] for v in files_state.values())
    week = sum(v.get("week", 0) for v in files_state.values())
    resets = [v["weekReset"] for v in files_state.values() if v.get("weekReset")]
    return total, today, week, (min(resets) if resets else 0)


# ---------------------------------------------------------------- opencode

def scan_opencode() -> tuple[int, int, int, int]:
    if not OPENCODE_DB.exists():
        return 0, 0, 0, 0
    day0_ms = int(today_start().timestamp() * 1000)
    week0_ms = int((datetime.now() - timedelta(days=7)).timestamp() * 1000)
    uri = f"file:{OPENCODE_DB}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(json_extract(data, '$.tokens.total')), 0),
              COALESCE(SUM(CASE WHEN time_created >= ? THEN json_extract(data, '$.tokens.total') ELSE 0 END), 0),
              COALESCE(SUM(CASE WHEN time_created >= ? THEN json_extract(data, '$.tokens.total') ELSE 0 END), 0),
              MIN(CASE WHEN time_created >= ? THEN time_created END)
            FROM message
            WHERE json_extract(data, '$.role') = 'assistant'
              AND json_extract(data, '$.tokens.total') IS NOT NULL
            """,
            (day0_ms, week0_ms, week0_ms),
        ).fetchone()
        # reset da janela móvel: quando o uso mais antigo dos últimos 7d expira
        week_reset = int(row[3]) // 1000 + 7 * 86400 if row[3] else 0
        return int(row[0]), int(row[1]), int(row[2]), week_reset
    finally:
        conn.close()


def scan_opencode_limit_alert(state: dict) -> list[dict]:
    """Detecta erros recentes de cota nos logs do OpenCode, sem reler o arquivo todo."""
    if not OPENCODE_LOG.exists():
        return []

    scan = state.setdefault("opencode_log", {})
    first_scan = "offset" not in scan
    try:
        size = OPENCODE_LOG.stat().st_size
        offset = int(scan.get("offset", 0))
        if offset > size:  # arquivo truncado/rotacionado
            offset = 0
        if first_scan:
            offset = max(0, size - 131072)

        candidate = None
        with open(OPENCODE_LOG, "rb") as f:
            f.seek(offset)
            if offset:
                f.readline()  # descarta uma linha parcial ao iniciar no fim do arquivo
            for raw in f:
                line = raw.decode("utf-8", errors="ignore")
                provider = re.search(r'(?:^|\s)providerID=(?:"([^"]*)"|([^\s]+))', line)
                if not provider or (provider.group(1) or provider.group(2)) != "opencode":
                    continue
                lower = line.lower()
                if not any(term in lower for term in (
                    "free usage limit reached", "free usage exceeded",
                    "rate limit exceeded", "usage limit exceeded",
                    "quota exceeded", "too many requests",
                )):
                    continue

                match = re.search(r'(?:^|\s)timestamp=(?:"([^"]*)"|([^\s]+))', line)
                timestamp = (match.group(1) or match.group(2)) if match else ""
                event_dt = parse_iso(timestamp)
                event_ts = int(event_dt.timestamp()) if event_dt else int(time.time())
                age = time.time() - event_ts
                if first_scan and not (-300 <= age <= 7200):
                    continue  # na primeira leitura, ignora eventos antigos do histórico

                candidate = {
                    "k": "exhausted", "tool": "opencode", "pct": 100,
                    "band": 100, "ts": event_ts,
                }

            scan["offset"] = f.tell()
            scan["initialized"] = True
    except (OSError, ValueError) as e:
        log(f"erro ao ler log de limites do OpenCode: {e}")
        return []

    if not candidate:
        return []
    alert_day = datetime.fromtimestamp(candidate["ts"]).date().isoformat()
    if scan.get("last_limit_alert_day") == alert_day:
        return []

    scan["last_limit_alert_day"] = alert_day
    log("ALERTA OpenCode atingiu limite de uso gratuito")
    return [candidate]


def short_model_name(tool: str, model: str) -> str:
    """Nome curto pro display: tira o prefixo do provedor do próprio tool."""
    name = model.rsplit("/", 1)[-1] if "/" in model else model
    prefix = {"claude": "claude-", "codex": "gpt-"}.get(tool)
    if prefix and name.startswith(prefix) and len(name) > len(prefix):
        name = name[len(prefix):]
    return name or model


# ---------------------------------------------------------------- limites

def scan_codex_limit() -> dict | None:
    """Le o rate_limit atual (used_percent/resets_at) dos arquivos mais recentes do Codex."""
    try:
        files = sorted(
            glob.glob(str(CODEX_DIR / "**" / "*.jsonl"), recursive=True),
            key=os.path.getmtime,
            reverse=True,
        )[:3]
    except OSError:
        return None
    for path in files:
        last = None
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rl = (d.get("payload") or {}).get("rate_limits") or d.get("rate_limits")
                    if rl and rl.get("primary"):
                        last = rl
        except OSError:
            continue
        if last:
            return last
    return None


def scan_codex_window_tokens(state: dict, resets_at: int, minutes: int) -> int:
    """Tokens das requisições do Codex dentro da janela oficial atual.

    Janela = [resets_at - minutes, resets_at]; soma o total_tokens dos eventos
    token_count. Cacheado no state por 5min (janelas longas custam reler os
    logs). Arquivos com mtime anterior ao início não têm eventos na janela
    (os logs são append-only por sessão).
    """
    if not resets_at or not minutes:
        return 0
    start = resets_at - minutes * 60
    cache = state.setdefault("codex_window_cache", {})
    key = f"{resets_at}:{minutes}"
    now = int(time.time())
    if cache.get("key") == key and now - int(cache.get("ts") or 0) < 300:
        return int(cache.get("used") or 0)
    used = 0
    for path in glob.glob(str(CODEX_DIR / "**" / "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(path) < start:
                continue
            with open(path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"token_count"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    ts = parse_iso(d.get("timestamp", ""))
                    stamp = int(ts.timestamp()) if ts else 0
                    if stamp < start or stamp > resets_at:
                        continue
                    u = ((d.get("payload") or {}).get("info") or {}).get("last_token_usage") or {}
                    used += int(u.get("total_tokens") or ((u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)) or 0)
        except OSError:
            continue
    cache.update(key=key, ts=now, used=used)
    return used


def model_context_limit(tool: str, model: str) -> int:
    """Busca somente limites de contexto publicados no catálogo local."""
    try:
        catalog = json.loads(MODEL_CATALOG.read_text(encoding="utf-8"))
        providers = catalog.get("providers", catalog)
        for provider in providers.values():
            models = provider.get("models", {}) if isinstance(provider, dict) else {}
            item = models.get(model) if isinstance(models, dict) else None
            limit = (item or {}).get("limit", {})
            value = limit.get("context") or limit.get("input")
            if isinstance(value, (int, float)) and value > 0:
                return int(value)
    except (OSError, ValueError, AttributeError):
        pass
    return -1


_price_cache: dict = {}


def _price_index(tool: str) -> dict:
    """Índice id-do-modelo -> custo (USD/1M tokens) do catálogo local.

    O mesmo modelo aparece em vários provedores com preços diferentes; a
    prioridade é o provedor canônico da ferramenta (anthropic/openai),
    depois o provedor "opencode", depois qualquer um. Cache por mtime.
    """
    try:
        mtime = MODEL_CATALOG.stat().st_mtime
    except OSError:
        return {}
    cached = _price_cache.get(tool)
    if cached and cached[0] == mtime:
        return cached[1]
    index: dict = {}
    try:
        catalog = json.loads(MODEL_CATALOG.read_text(encoding="utf-8"))
        providers = catalog.get("providers", catalog) if isinstance(catalog, dict) else {}
        priority = {"claude": ["anthropic", "opencode"], "codex": ["openai", "opencode"]}.get(tool, [])
        ordered = [p for p in priority if p in providers] + [p for p in providers if p not in priority]
        for pid in ordered:
            prov = providers.get(pid) or {}
            models = prov.get("models", {}) if isinstance(prov, dict) else {}
            if not isinstance(models, dict):
                continue
            for mid, item in models.items():
                cost = (item or {}).get("cost") if isinstance(item, dict) else None
                if not isinstance(cost, dict) or ("input" not in cost and "output" not in cost):
                    continue
                bare = str(mid).rsplit("/", 1)[-1].split("@")[0]
                index.setdefault(bare, cost)  # primeiro da prioridade vence
    except (OSError, ValueError, AttributeError, TypeError):
        return {}
    _price_cache[tool] = (mtime, index)
    return index


def model_price(tool: str, model: str) -> dict | None:
    """Preço do catálogo para o modelo, tolerando sufixos de data/provider."""
    if not model:
        return None
    index = _price_index(tool)
    if not index:
        return None
    bare = model.rsplit("/", 1)[-1]
    for cand in (model, bare):
        if cand in index:
            return index[cand]
    stripped = re.sub(r"-\d{8}$", "", bare.split("@")[0])  # claude-sonnet-4-5-20250929 -> claude-sonnet-4-5
    if stripped in index:
        return index[stripped]
    best_id, best = "", None
    for mid, cost in index.items():
        if (stripped.startswith(mid) or mid.startswith(stripped)) and len(mid) > len(best_id):
            best_id, best = mid, cost
    return best


def _cost_usd(price: dict | None, inp: int, out: int, cache_read: int = 0, cache_write: int = 0) -> float:
    """Custo estimado (USD) de uma requisição; ignora tiers de contexto do catálogo."""
    if not price:
        return 0.0
    cache_read_price = price.get("cache_read")
    if cache_read_price is None:
        cache_read_price = price.get("input") or 0
    cache_write_price = price.get("cache_write")
    if cache_write_price is None:
        cache_write_price = price.get("input") or 0
    return (
        inp * float(price.get("input") or 0)
        + out * float(price.get("output") or 0)
        + cache_read * float(cache_read_price)
        + cache_write * float(cache_write_price)
    ) / 1_000_000


def latest_context_detailed(tool: str) -> dict:
    """Contexto da sessão mais recente da ferramenta + sessão/projeto dela.

    Retorna {used, limit, source, session, cwd, model}; used=-1 = indisponível.
    A sessão escolhida é a da requisição mais recente (não apenas o arquivo
    mais recente), então contexto/projeto/sessão contam a mesma história.
    """
    result = {"used": -1, "limit": -1, "source": "indisponivel", "session": "", "cwd": "", "model": ""}
    try:
        if tool == "codex":
            files = sorted(glob.glob(str(CODEX_DIR / "**" / "*.jsonl"), recursive=True), key=os.path.getmtime, reverse=True)[:3]
            best = None  # (stamp, used, window, session, cwd)
            for path in files:
                session_id, cwd = "", ""
                with open(path, encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if '"session_meta"' in line and not session_id:
                            try:
                                meta = (json.loads(line).get("payload") or {})
                                session_id, cwd = str(meta.get("id") or ""), str(meta.get("cwd") or "")
                            except (json.JSONDecodeError, AttributeError):
                                pass
                            continue
                        if '"token_count"' not in line:
                            continue
                        try: d = json.loads(line)
                        except json.JSONDecodeError: continue
                        p = d.get("payload") or {}; info = p.get("info") or {}
                        window = info.get("model_context_window")
                        used = (info.get("last_token_usage") or {}).get("input_tokens")
                        ts = parse_iso(d.get("timestamp", ""))
                        stamp = ts.timestamp() if ts else 0
                        if window and used is not None and (best is None or stamp >= best[0]):
                            best = (stamp, int(used), int(window), session_id, cwd)
            if best:
                result.update(used=best[1], limit=best[2], source="codex", session=best[3], cwd=best[4])
                return result
        elif tool == "opencode" and OPENCODE_DB.exists():
            with sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=3) as conn:
                row = conn.execute("SELECT session_id, json_extract(data,'$.modelID'), COALESCE(json_extract(data,'$.tokens.input'),0)+COALESCE(json_extract(data,'$.tokens.cache.read'),0)+COALESCE(json_extract(data,'$.tokens.cache.write'),0) FROM message WHERE json_extract(data,'$.role')='assistant' ORDER BY time_created DESC LIMIT 1").fetchone()
                if row:
                    result["session"], result["model"], result["used"] = str(row[0] or ""), str(row[1] or ""), int(row[2] or 0)
                    if result["session"]:
                        try:
                            srow = conn.execute("SELECT directory FROM session WHERE id = ?", (result["session"],)).fetchone()
                            if srow: result["cwd"] = str(srow[0] or "")
                        except sqlite3.Error:
                            pass
            if result["used"] >= 0:
                limit = model_context_limit(tool, result["model"]) if result["model"] else -1
                if limit > 0:
                    result.update(limit=limit, source="catalogo")
                    return result
                return result  # sessão/projeto ainda valem mesmo sem limite conhecido
        elif tool == "claude":
            files = sorted(glob.glob(str(CLAUDE_DIR / "**" / "*.jsonl"), recursive=True), key=os.path.getmtime, reverse=True)[:3]
            per_session: dict = {}
            for path in files:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if '"usage"' not in line: continue
                        try: d = json.loads(line)
                        except json.JSONDecodeError: continue
                        m = (d.get("message") or {}); u = m.get("usage") or {}
                        ts = parse_iso(d.get("timestamp", "")); stamp = ts.timestamp() if ts else 0
                        sid = str(d.get("sessionId") or Path(path).stem)
                        entry = (stamp, str(m.get("model", "")), int(u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)), str(d.get("cwd") or ""))
                        if sid not in per_session or stamp >= per_session[sid][0]:
                            per_session[sid] = entry
            if per_session:
                sid, (_, model, used, cwd) = max(per_session.items(), key=lambda kv: kv[1][0])
                result.update(used=used, session=sid, cwd=cwd, model=model)
                limit = model_context_limit(tool, model) if model else -1
                if limit > 0:
                    result.update(limit=limit, source="catalogo")
                return result
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass
    return result


def latest_context(tool: str) -> tuple[int, int, str]:
    """Compatibilidade: (usado, limite, fonte) da sessão mais recente."""
    d = latest_context_detailed(tool)
    return d["used"], d["limit"], d["source"]


_history_cache: dict = {"at": 0, "value": {"days": HISTORY_DAYS, "items": []}, "days": HISTORY_DAYS}
_history_lock = threading.Lock()


def _slice_history(value: dict, days: int) -> dict:
    if days >= int(value.get("days") or HISTORY_DAYS):
        return value
    cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
    return {"days": days, "items": [i for i in value["items"] if i["date"] >= cutoff]}


def _history_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(HISTORY_DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_usage (
          date TEXT NOT NULL, tool TEXT NOT NULL, model TEXT NOT NULL,
          source TEXT NOT NULL DEFAULT 'jsonl',
          input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,
          cache INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
          cost REAL NOT NULL DEFAULT 0,
          PRIMARY KEY (date, tool, model, source)
        )
        """
    )
    return conn


def _flush_history_deltas(conn: sqlite3.Connection, delta: dict, keep_iso: str) -> None:
    rows = []
    for day, per_model in delta.items():
        if day < keep_iso:
            continue
        for acc in per_model.values():
            rows.append((day, acc["tool"], acc["model"] or "desconhecido", "jsonl",
                         acc["input"], acc["output"], acc["cache"], acc["tokens"], acc["cost"]))
    if rows:
        conn.executemany(
            """
            INSERT INTO daily_usage(date, tool, model, source, input, output, cache, tokens, cost)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(date, tool, model, source) DO UPDATE SET
              input = daily_usage.input + excluded.input,
              output = daily_usage.output + excluded.output,
              cache = daily_usage.cache + excluded.cache,
              tokens = daily_usage.tokens + excluded.tokens,
              cost = daily_usage.cost + excluded.cost
            """,
            rows,
        )


def _rebuild_opencode_history(conn: sqlite3.Connection, keep_iso: str, now_dt: datetime) -> None:
    """Recalcula a fatia OpenCode no SQLite a partir do banco do OpenCode.

    Reconstruir (apagar + inserir) sai barato, cobre mensagens editadas e
    mantém uma única fonte de leitura para o /history.
    """
    conn.execute("DELETE FROM daily_usage WHERE source = 'opencode'")
    if not OPENCODE_DB.exists():
        return
    since_ms = int((now_dt - timedelta(days=HISTORY_RETENTION_DAYS)).timestamp() * 1000)
    agg: dict = {}
    with sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=5) as oc:
        for raw, in oc.execute("SELECT data FROM message WHERE json_extract(data,'$.role')='assistant' AND time_created >= ?", (since_ms,)):
            d = json.loads(raw); tok = d.get("tokens") or {}; cache = tok.get("cache") or {}
            created = int((d.get("time") or {}).get("created") or 0)
            if created <= 0:
                continue
            day = datetime.fromtimestamp(created / 1000).date().isoformat()
            if day < keep_iso:
                continue
            key = (day, str(d.get("providerID", "opencode")), str(d.get("modelID", "") or "desconhecido"))
            acc = agg.setdefault(key, [0, 0, 0, 0, 0.0])
            inp, out = int(tok.get("input") or 0), int(tok.get("output") or 0)
            cache_part = int(cache.get("read") or 0) + int(cache.get("write") or 0)
            acc[0] += inp
            acc[1] += out
            acc[2] += cache_part
            acc[3] += int(tok.get("total") or (inp + out + cache_part))
            acc[4] += float(d.get("cost") or 0)
    conn.executemany(
        "INSERT INTO daily_usage(date, tool, model, source, input, output, cache, tokens, cost) VALUES (?,?,?,?,?,?,?,?,?)",
        [(day, tool, model, "opencode", a[0], a[1], a[2], a[3], a[4]) for (day, tool, model), a in agg.items()],
    )


def _history_scan_jsonl(path: Path, st: dict, parser, delta: dict) -> None:
    """Le somente o trecho novo do jsonl (offset por arquivo) e acumula deltas.

    Os agregados do ciclo vão para `delta` (dia -> ferramenta|modelo -> acc) e
    são gravados no SQLite ao fim do ciclo; o state guarda só offset/size.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return
    if st.get("size") == size and st.get("offset") == size:
        return
    offset = int(st.get("offset", 0))
    if offset > size:  # truncado/rotacionado: recomeça do zero
        offset = 0
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            while True:
                raw = f.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    break  # última linha incompleta: fica pro próximo ciclo
                st["offset"] = f.tell()
                line = raw.decode("utf-8", errors="ignore")
                if '"session_meta"' in line:
                    # modelo da sessao (Codex): base_instructions.provenance.model
                    try:
                        meta = json.loads(line).get("payload") or {}
                        prov = (meta.get("base_instructions") or {}).get("provenance") or {}
                        sess_model = prov.get("model") or meta.get("model")
                        if sess_model:
                            st["model"] = str(sess_model)
                    except (json.JSONDecodeError, AttributeError):
                        pass
                    continue
                if '"usage"' not in line and '"token_count"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if st.get("model") and isinstance(rec, dict):
                    rec.setdefault("_buddy_model", st["model"])
                parser(delta, rec)
        st["size"] = size
    except OSError:
        return


def _history_codex(rows: dict, d: dict) -> None:
    p = d.get("payload") or {}
    info = p.get("info") or d.get("info") or {}
    u = info.get("last_token_usage") or {}
    ts = parse_iso(d.get("timestamp", ""))
    if not ts or not u:
        return
    model = str(info.get("model") or d.get("_buddy_model") or "codex")
    acc = rows.setdefault(ts.date().isoformat(), {}).setdefault(
        "codex|" + model,
        {"tool": "codex", "model": model, "input": 0, "output": 0, "cache": 0, "tokens": 0, "cost": 0.0},
    )
    inp, out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    cached = int(u.get("cached_input_tokens") or 0)
    acc["input"] += inp
    acc["output"] += out
    acc["cache"] += cached
    acc["tokens"] += inp + out
    # input_tokens do Codex inclui os de cache: cobra cache_read à parte.
    # Sem modelo identificado (arquivo antigo), estima pelo modelo atual dele.
    price = model_price("codex", model) or model_price("codex", "gpt-6-luna") or model_price("codex", "gpt-5-codex")
    acc["cost"] += _cost_usd(price, max(0, inp - cached), out, cache_read=cached)


def _history_claude(rows: dict, d: dict) -> None:
    if d.get("type") != "assistant":
        return
    m = d.get("message") or {}
    u = m.get("usage") or {}
    ts = parse_iso(d.get("timestamp", ""))
    if not ts or not u:
        return
    inp = int(u.get("input_tokens") or 0)
    cache_c = int(u.get("cache_creation_input_tokens") or 0)
    cache_r = int(u.get("cache_read_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    if inp + cache_c + cache_r + out == 0:
        return
    model = str(m.get("model", ""))
    acc = rows.setdefault(ts.date().isoformat(), {}).setdefault(
        "claude|" + model,
        {"tool": "claude", "model": model, "input": 0, "output": 0, "cache": 0, "tokens": 0, "cost": 0.0},
    )
    acc["input"] += inp
    acc["output"] += out
    acc["cache"] += cache_c + cache_r
    acc["tokens"] += inp + cache_c + cache_r + out
    acc["cost"] += _cost_usd(model_price("claude", model), inp, out, cache_read=cache_r, cache_write=cache_c)


def collect_history(state: dict, days: int = HISTORY_DAYS, force: bool = False) -> dict:
    """Agregados por dia/ferramenta/modelo (até 30d), persistidos em SQLite.

    Codex/Claude: jsonl incrementais (offset no state) gravados como deltas.
    OpenCode: fatia reconstruída do banco dele a cada ciclo. O cache guarda a
    janela cheia (30d); pedidos menores são fatiados dele.
    """
    days = max(1, min(int(days or HISTORY_DAYS), HISTORY_DAYS))
    with _history_lock:
        if not force and time.time() - _history_cache["at"] < 60 and _history_cache.get("days", 0) >= days:
            return _slice_history(_history_cache["value"], days)
        now_dt = datetime.now()
        since_iso = (now_dt - timedelta(days=HISTORY_DAYS - 1)).date().isoformat()
        keep_iso = (now_dt - timedelta(days=HISTORY_RETENTION_DAYS)).date().isoformat()

        history_state = state.setdefault("history", {})
        if history_state.get("version") != HISTORY_VERSION:
            log("histórico: migrando para SQLite (releitura única dos logs)")
            history_state["files"] = {}
            history_state["version"] = HISTORY_VERSION
        files_state = history_state.setdefault("files", {})
        delta: dict = {}
        seen = set()
        for path in glob.glob(str(CODEX_DIR / "**" / "*.jsonl"), recursive=True):
            seen.add(path)
            _history_scan_jsonl(Path(path), files_state.setdefault(path, {}), _history_codex, delta)
        for path in glob.glob(str(CLAUDE_DIR / "**" / "*.jsonl"), recursive=True):
            seen.add(path)
            _history_scan_jsonl(Path(path), files_state.setdefault(path, {}), _history_claude, delta)
        for path in list(files_state):
            if path not in seen:
                del files_state[path]  # arquivo apagado

        items: list = []
        conn = None
        try:
            conn = _history_connect()
            _flush_history_deltas(conn, delta, keep_iso)
            _rebuild_opencode_history(conn, keep_iso, now_dt)
            conn.execute("DELETE FROM daily_usage WHERE date < ?", (keep_iso,))
            conn.commit()
            rows = conn.execute(
                "SELECT date, tool, model, input, output, cache, tokens, cost FROM daily_usage WHERE date >= ? ORDER BY date, tool, model",
                (since_iso,),
            ).fetchall()
            items = [{"date": r[0], "tool": r[1], "model": r[2], "input": r[3], "output": r[4], "cache": r[5], "tokens": r[6], "cost": r[7]} for r in rows]
        except (sqlite3.Error, OSError) as e:
            log(f"erro no histórico SQLite: {e}")
            items = []
        finally:
            if conn is not None:
                conn.close()

        result = {"days": HISTORY_DAYS, "items": items}
        _history_cache["at"] = time.time()
        _history_cache["value"] = result
        _history_cache["days"] = HISTORY_DAYS
        return _slice_history(result, days)


def scan_activity(installed: dict) -> tuple[bool, str | None]:
    """(ativo, ferramenta) - algum log de CLI escrito nos ultimos 90s = trabalhando."""
    cutoff = time.time() - 90
    best_mtime = 0.0
    best_tool = None
    sources = []
    if installed.get("codex"):
        sources.append(("codex", str(CODEX_DIR / "**" / "*.jsonl")))
    if installed.get("claude"):
        sources.append(("claude", str(CLAUDE_DIR / "**" / "*.jsonl")))
    if installed.get("opencode") and OPENCODE_DB.exists():
        sources.append(("opencode", str(OPENCODE_DB) + "*"))
    for tid, pattern in sources:
        for path in glob.glob(pattern, recursive=True):
            try:
                m = os.path.getmtime(path)
            except OSError:
                continue
            if m > best_mtime:
                best_mtime = m
                best_tool = tid
    return best_mtime >= cutoff, (best_tool if best_mtime >= cutoff else state_last_tool())


_last_active_tool_holder: dict = {}


def state_last_tool() -> str | None:
    return _last_active_tool_holder.get("tool")


# ---------------------------------------------------------------- alertas

def _fit_slope(samples: list) -> float:
    """Regressão linear (mínimos quadrados) de pct x hora; retorna %/hora."""
    if len(samples) < 2:
        return 0.0
    t0 = float(samples[0]["ts"])
    xs = [(float(s["ts"]) - t0) / 3600.0 for s in samples]
    ys = [float(s["pct"]) for s in samples]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom


def _seasonal_eta(samples: list, now: int, pct: float, base_slope: float) -> float | None:
    """Horas até 100% integrando o ritmo típico de cada hora do dia.

    Os pesos vêm das próprias amostras (7d): para cada hora, a taxa média de
    ganho de % observada. Sem histórico suficiente, retorna None (usa a reta).
    """
    buckets: dict = {}  # hora -> [soma_delta_pct, soma_horas]
    total_delta = total_hours = 0.0
    for a, b in zip(samples, samples[1:]):
        if a.get("resetAt") != b.get("resetAt"):
            continue  # virada de janela: pct cai, não é ritmo de uso
        dt = float(b["ts"] - a["ts"]) / 3600.0
        dp = float(b["pct"] - a["pct"])
        if dt <= 0 or dt > 0.5 or dp < 0:
            continue
        hour = datetime.fromtimestamp(int(a["ts"])).hour
        acc = buckets.setdefault(hour, [0.0, 0.0])
        acc[0] += dp; acc[1] += dt
        total_delta += dp; total_hours += dt
    if len(buckets) < 6 or total_hours <= 0 or total_delta <= 0 or base_slope <= 0:
        return None
    global_rate = total_delta / total_hours
    factors = {h: (d / dt) / global_rate for h, (d, dt) in buckets.items() if dt > 0}
    step = 900  # 15min
    t, p = now, float(pct)
    deadline = now + 30 * 86400
    while p < 100 and t < deadline:
        p += base_slope * factors.get(datetime.fromtimestamp(t).hour, 1.0) * (step / 3600.0)
        t += step
    return (t - now) / 3600.0 if p >= 100 else None


def _update_throughput(state: dict, tools: list, now: int) -> dict:
    """Tokens/min por ferramenta (janela ~10min) a partir do total acumulado.

    Também grava entry["tpm"]. Amostras a cada >=60s, retenção de 2h.
    """
    rates: dict = {}
    tp = state.setdefault("throughput_samples", {})
    for entry in tools:
        tid = entry["id"]
        hist = tp.setdefault(tid, [])
        # total encolheu (arquivo apagado/rotacionado): recomeça a série
        if hist and entry["total"] < hist[-1].get("total", 0):
            hist.clear()
        if not hist or now - hist[-1]["ts"] >= 60:
            hist.append({"ts": now, "total": entry["total"]})
        hist[:] = [s for s in hist if now - s["ts"] <= 7200][-180:]
        rate = 0.0
        baseline = None
        for s in hist:
            if s["ts"] <= now - 600:
                baseline = s
            else:
                break
        if baseline is not None:
            window = now - baseline["ts"]
            if window >= 540:
                rate = max(0, entry["total"] - baseline["total"]) / window * 60.0
        entry["tpm"] = int(round(rate))
        if rate > 0:
            rates[tid] = rate
    return rates


def band_for(pct: float) -> int:
    if pct >= 100:
        return 100
    if pct >= 90:
        return 90
    if pct >= 80:
        return 80
    return 0


def fire_webhooks(alerts: list) -> None:
    """Dispara o webhook opcional (webhook.json) só para alertas severos, sem bloquear."""
    url = load_webhook_url()
    if not url:
        return
    severe = [a for a in alerts if a.get("k") in ("exhausted", "loop") or (a.get("k") in ("limit", "budget") and int(a.get("band") or 0) >= 100)]
    if not severe:
        return

    def _send():
        import urllib.request
        for a in severe:
            try:
                text = f"Buddy: {a.get('k')} {a.get('tool')} " + " ".join(f"{k}={a[k]}" for k in ("pct", "band", "tpm") if k in a)
                if "ntfy" in url:
                    data = text.encode()
                    headers = {"Title": "Buddy"}
                else:
                    data = json.dumps({"text": text, "alert": a}).encode()
                    headers = {"Content-Type": "application/json"}
                req = urllib.request.Request(url, data=data, headers=headers)
                urllib.request.urlopen(req, timeout=5).read()
            except Exception as e:
                log(f"webhook falhou: {e}")

    threading.Thread(target=_send, daemon=True).start()


def build_alerts(state: dict, tools: list, active: bool, active_tool: str | None, rates: dict | None = None, budget_costs: dict | None = None, budgets: dict | None = None) -> list:
    """Alertas com dedupe: fila /alert, limites, contexto, loop, orçamento e término."""
    alerts = []
    now = int(time.time())

    # fila recebida dos hooks via POST /alert
    alerts.extend(BuddyHandler.drain_alerts())
    alerts.extend(scan_opencode_limit_alert(state))

    # faixas de limite (80/90/100) por ferramenta, re-armam quando a janela muda
    bands = state.setdefault("alert_bands", {})
    for t in tools:
        pct = t.get("pct", -1)
        if pct is None or pct < 0:
            continue
        st = bands.setdefault(t["id"], {"band": 0, "resets_at": None})
        if st.get("resets_at") != t.get("resetAt"):
            st["band"] = 0
            st["resets_at"] = t.get("resetAt")
        nb = band_for(pct)
        if nb > st["band"]:
            st["band"] = nb
            alerts.append({"k": "limit", "tool": t["id"], "band": nb, "pct": int(pct), "ts": now})
            log(f"ALERTA limite {t['id']} {pct:.0f}% >= {nb}%")

    # Contexto é um limite por conversa/sessão, distinto da cota da ferramenta.
    # Alertar uma vez ao cruzar 90%; rearmar quando cair abaixo de 80%.
    context_bands = state.setdefault("context_alert_bands", {})
    for t in tools:
        pct = t.get("contextPct", -1)
        if pct is None or pct < 0:
            continue
        old = int(context_bands.get(t["id"], 0))
        if pct >= 90 and old < 90:
            alerts.append({"k": "context", "tool": t["id"], "pct": int(pct), "ts": now})
            log(f"ALERTA contexto {t['id']} {pct}%")
            context_bands[t["id"]] = 90
        elif pct < 80:
            context_bands[t["id"]] = 0

    # loop/runaway: tokens/min sustentados muito acima do uso normal
    loop_at = state.setdefault("loop_alert_at", {})
    for tid, rate in (rates or {}).items():
        if rate < LOOP_TPM:
            continue
        if now - int(loop_at.get(tid, 0)) >= LOOP_COOLDOWN_S:
            loop_at[tid] = now
            alerts.append({"k": "loop", "tool": tid, "tpm": int(rate), "ts": now})
            log(f"ALERTA loop {tid}: {rate:.0f} tokens/min")

    # orçamento diário em USD (budgets.json), bandas 80/90/100 por dia
    budget_bands = state.setdefault("budget_bands", {})
    today = date.today().isoformat()
    for key, budget in (budgets or {}).items():
        if budget <= 0:
            continue
        pct = int(round(float((budget_costs or {}).get(key, 0)) / budget * 100))
        st = budget_bands.setdefault(key, {"day": today, "band": 0})
        if st.get("day") != today:
            st.update(day=today, band=0)
        nb = band_for(pct)
        if nb > int(st.get("band") or 0):
            st["band"] = nb
            alerts.append({"k": "budget", "tool": key, "pct": pct, "band": nb, "ts": now})
            log(f"ALERTA orçamento {key}: {pct}% de ${budget:.2f}/dia")

    # agente terminou de trabalhar (ativo -> parado)
    act = state.setdefault("activity", {"was_active": False, "tool": None})
    if act.get("was_active") and not active and act.get("tool"):
        alerts.append({"k": "done", "tool": act["tool"], "ts": now})
        log(f"ALERTA {act['tool']} terminou")
    act["was_active"] = active
    act["tool"] = active_tool or act.get("tool")
    _last_active_tool_holder["tool"] = active_tool or _last_active_tool_holder.get("tool")

    result = alerts[-6:]
    # snooze (POST /control): segura tudo exceto cota esgotada e loop
    if now < int(state.get("snooze_until") or 0):
        result = [a for a in result if a.get("k") in ("exhausted", "loop")]
    fire_webhooks(result)
    return result


# ---------------------------------------------------------------- payload

def collect(installed: dict, state: dict) -> dict:
    tools = []
    limits = load_limits()
    meta = [
        ("codex", "Codex", scan_codex),
        ("claude", "Claude", scan_claude),
        ("opencode", "OpenCode", None),
    ]
    for tid, name, fn in meta:
        if not installed.get(tid):
            continue
        week = None
        week_reset = 0
        try:
            if tid == "opencode":
                total, today, week, week_reset = scan_opencode()
            elif tid == "claude":
                total, today, week, week_reset = fn(state)
            else:
                total, today = fn(state)
        except Exception as e:
            log(f"erro ao ler {tid}: {e}")
            total, today, week = 0, 0, None
        entry = {
            "id": tid, "name": name, "total": total, "today": today,
            "pct": -1, "resetAt": 0, "window": "",
            "quotaUsed": 0, "quotaTotal": -1, "quotaEstimated": False,
        }
        ctx = latest_context_detailed(tid)
        used_ctx, limit_ctx = ctx["used"], ctx["limit"]
        entry["contextPct"] = min(100, max(0, int(round(used_ctx / limit_ctx * 100)))) if used_ctx >= 0 and limit_ctx > 0 else -1
        entry["contextSource"] = ctx["source"]
        entry["session"] = ctx["session"][:8]
        entry["cwd"] = ctx["cwd"]
        entry["project"] = Path(ctx["cwd"]).name if ctx["cwd"] else ""

        # limite semanal manual (limits.json) tem prioridade; resetAt = quando o
        # uso mais antigo da janela móvel de 7d expira (destrava ETA/risco)
        manual = limits.get(tid)
        if isinstance(manual, (int, float)) and manual > 0 and week is not None:
            entry["pct"] = min(100, int(round(week / manual * 100)))
            entry["week"] = week
            entry["window"] = "7d"
            entry["resetAt"] = int(week_reset or 0)
            entry["quotaUsed"] = int(week)
            entry["quotaTotal"] = int(manual)

        # Codex: usa o percentual mais alto entre as janelas oficiais ativas
        # (por exemplo, 5h e 7 dias), para refletir a cota mais próxima do limite.
        if tid == "codex" and entry["pct"] < 0:
            try:
                codex_rl = scan_codex_limit()
            except Exception:
                codex_rl = None
            if codex_rl:
                windows = [
                    w for w in (codex_rl.get("primary"), codex_rl.get("secondary"))
                    if isinstance(w, dict)
                ]
                windows = [
                    (float(w.get("used_percent", -1)), w)
                    for w in windows
                    if float(w.get("used_percent", -1)) >= 0
                ]
                if windows:
                    raw, limiting_window = max(windows, key=lambda item: item[0])
                    entry["pct"] = min(100, int(round(raw)))
                    entry["resetAt"] = int(limiting_window.get("resets_at") or 0)
                    minutes = int(limiting_window.get("window_minutes") or 0)
                    entry["window"] = (
                        "5h" if minutes == 300 else
                        "7d" if minutes == 10080 else
                        f"{minutes}m" if minutes > 0 else ""
                    )
                    # total x consumido da janela oficial: consumido sai dos logs;
                    # o total e estimado do used_percent oficial (a conta nao expoe o teto em tokens)
                    used_win = scan_codex_window_tokens(state, entry["resetAt"], minutes)
                    entry["quotaUsed"] = used_win
                    entry["quotaEstimated"] = True
                    if raw >= 1 and used_win > 0:
                        entry["quotaTotal"] = int(round(used_win / (raw / 100.0)))

        tools.append(entry)

    # Projeções: regressão linear sobre as amostras da janela atual (mesmo
    # resetAt), ajustada pela sazonalidade por hora do dia (amostras de 7d).
    now = int(time.time())
    samples = state.setdefault("usage_samples", {})
    for entry in tools:
        tid = entry["id"]
        hist = samples.setdefault(tid, [])
        if entry["pct"] >= 0:
            if not hist or now - hist[-1].get("ts", 0) >= 300:
                hist.append({"ts": now, "pct": entry["pct"], "resetAt": entry["resetAt"]})
            hist[:] = [s for s in hist if now - s.get("ts", 0) <= 7 * 86400][-2016:]
        entry["etaHours"] = -1
        entry["riskBeforeReset"] = False
        if entry["pct"] >= 100 and entry["resetAt"] > now:
            entry["etaHours"] = 0
            entry["riskBeforeReset"] = True
        elif entry["pct"] >= 0 and entry["resetAt"] > now and len(hist) >= 2:
            group = [s for s in hist if s.get("resetAt") == entry["resetAt"]]
            recent = [s for s in group if now - s.get("ts", 0) <= 86400]
            use = recent if len(recent) >= 3 and recent[-1]["ts"] - recent[0]["ts"] >= 900 else group
            slope = _fit_slope(use) if len(use) >= 2 else 0.0  # %/hora
            if slope > 0:
                eta = _seasonal_eta(hist, now, entry["pct"], slope)
                if eta is None:
                    eta = (100 - entry["pct"]) / slope
                eta = max(0.0, min(eta, 999.0))
                entry["etaHours"] = round(eta, 1)
                entry["riskBeforeReset"] = eta * 3600 < entry["resetAt"] - now

    history = collect_history(state)
    today_iso = date.today().isoformat()
    daily = {}
    for item in history["items"]:
        if item["date"] != today_iso:
            continue
        key = (item["tool"], item["model"])
        rec = daily.setdefault(key, {
            "tool": key[0], "model": key[1], "short": short_model_name(key[0], key[1]),
            "tokens": 0, "output": 0, "cache": 0, "cost": 0.0,
        })
        rec["tokens"] += item["tokens"]; rec["output"] += item["output"]
        rec["cache"] += item["cache"]; rec["cost"] += item["cost"]
    day_output = sum(r["output"] for r in daily.values())
    for rec in daily.values():
        rec["share"] = min(100, round(rec["output"] / day_output * 100)) if day_output else 0
    models = sorted(daily.values(), key=lambda r: r["tokens"], reverse=True)[:3]

    # custo de hoje por ferramenta (orçamento em $) + throughput (anti-loop)
    budgets = load_budgets()
    cost_by_key = {"codex": 0.0, "claude": 0.0, "opencode": 0.0}
    for item in history["items"]:
        if item["date"] != today_iso:
            continue
        key = item["tool"] if item["tool"] in ("codex", "claude") else "opencode"
        cost_by_key[key] += float(item["cost"] or 0)
    for entry in tools:
        entry["costToday"] = round(cost_by_key.get(entry["id"], 0.0), 4)
        budget = budgets.get(entry["id"])
        entry["budgetPct"] = min(999, int(round(entry["costToday"] / budget * 100))) if budget else -1
    rates = _update_throughput(state, tools, now)

    active, active_tool = scan_activity(installed)
    alerts = build_alerts(state, tools, active, active_tool, rates=rates, budget_costs=cost_by_key, budgets=budgets)

    night_override = str(state.get("night_override") or "")
    night = True if night_override == "on" else False if night_override == "off" else is_night()

    return {
        "cmd": "data",
        "total": sum(t["total"] for t in tools),
        "today": sum(t["today"] for t in tools),
        "active": active,
        "activeTool": active_tool or "",
        "night": night,
        "nightOverride": night_override,
        "snoozeUntil": int(state.get("snooze_until") or 0),
        "tools": tools,
        "models": models,
        "alerts": alerts,
    }


# ---------------------------------------------------------------- broadcast

def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def broadcast_loop(http_port: int) -> None:
    """Anuncia o IP do agent na rede para o ESP se reencontrar quando o IP mudar."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    last_ip = None
    while True:
        try:
            ip = get_lan_ip()
            if ip != last_ip:
                log(f"agent em http://{ip}:{http_port}/data (broadcast udp {BROADCAST_PORT})")
                last_ip = ip
            msg = f"BUDDY {ip} {http_port}".encode()
            for target in ("255.255.255.255", "192.168.1.255"):
                try:
                    sock.sendto(msg, (target, BROADCAST_PORT))
                except OSError:
                    pass
        except Exception:
            pass
        time.sleep(5)


# ---------------------------------------------------------------- http

class BuddyHandler(BaseHTTPRequestHandler):
    payload: bytes = EMPTY_PAYLOAD
    state: dict = {}
    served = 0
    _alert_lock = threading.Lock()
    _alert_queue: list = []

    @classmethod
    def drain_alerts(cls) -> list:
        with cls._alert_lock:
            items = list(cls._alert_queue)
            cls._alert_queue.clear()
        return items

    def _token_ok(self) -> bool:
        expected = load_token()
        if not expected:
            return True
        auth = self.headers.get("Authorization", "")
        provided = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-Buddy-Token", "").strip()
        return hmac.compare_digest(provided, expected)

    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
            return body if isinstance(body, dict) else None
        except (ValueError, json.JSONDecodeError):
            return None

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/alert", "/control"):
            self.send_error(404)
            return
        if not self._token_ok():
            self._send_json(401, {"ok": False, "error": "token invalido"})
            return
        body = self._read_json()
        if body is None:
            self.send_error(400)
            return
        if path == "/alert":
            kind = body.get("k") or body.get("kind") or "attention"
            if kind not in ("attention", "done"):
                kind = "attention"
            src = body.get("src") or "cli"  # origem do alerta: cli (hooks) ou web (extensão)
            if src not in ("cli", "web"):
                src = "cli"
            alert = {"k": kind, "tool": body.get("tool") or "claude", "src": src, "ts": int(time.time())}
            with BuddyHandler._alert_lock:
                BuddyHandler._alert_queue.append(alert)
            log(f"alerta recebido via hook: {kind} ({alert['tool']})")
            self._send_json(200, {"ok": True})
            return
        # /control: snooze, noite manual e descarte de alertas pendentes.
        # O estado é persistido pelo loop principal no próximo ciclo.
        state = BuddyHandler.state
        action = str(body.get("action") or "")
        if action == "snooze":
            try:
                minutes = int(body.get("minutes") or 60)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "minutes invalido"})
                return
            minutes = max(1, min(minutes, 1440))
            state["snooze_until"] = int(time.time()) + minutes * 60
            log(f"control: snooze por {minutes}min")
        elif action == "unsnooze":
            state["snooze_until"] = 0
            log("control: snooze cancelado")
        elif action == "night":
            value = str(body.get("value") or "auto")
            if value not in ("on", "off", "auto"):
                self._send_json(400, {"ok": False, "error": "value invalido (on/off/auto)"})
                return
            state["night_override"] = "" if value == "auto" else value
            log(f"control: noite manual = {value}")
        elif action == "dismiss":
            dropped = BuddyHandler.drain_alerts()
            log(f"control: {len(dropped)} alerta(s) descartado(s)")
        else:
            self._send_json(400, {"ok": False, "error": "acao desconhecida"})
            return
        self._send_json(200, {"ok": True, "action": action,
                               "snoozeUntil": int(state.get("snooze_until") or 0),
                               "nightOverride": str(state.get("night_override") or "")})

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if path == "/ping":
            self._send_json(200, {"ok": True, "cmd": "ping"})
        elif path == "/data":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(BuddyHandler.payload)))
            self.end_headers()
            self.wfile.write(BuddyHandler.payload)
            BuddyHandler.served += 1
        elif path == "/history":
            try:
                days = int((query.get("days") or [HISTORY_DAYS])[0])
            except (TypeError, ValueError):
                days = HISTORY_DAYS
            try:
                self._send_json(200, collect_history(BuddyHandler.state, days=days))
            except Exception as e:
                log(f"erro em /history: {e}")
                self._send_json(500, {"ok": False, "error": str(e)})
        elif path == "/":
            try:
                body = DASHBOARD_PATH.read_bytes()
            except OSError:
                body = b"<!doctype html><meta charset='utf-8'><title>Buddy Agent</title><p>Buddy Agent - dashboard.html ausente"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        pass  # silencia log padrao do http.server


# ---------------------------------------------------------------- serial

def is_night() -> bool:
    h = datetime.now().hour
    return h >= NIGHT_START or h < NIGHT_END


def compact_for_serial(payload: dict) -> dict:
    """Payload minimo pro cabo USB: a serial perde bytes mais facil que HTTP.
    Descarta campos que o firmware copia mas o display nunca desenha."""
    return {
        "cmd": payload.get("cmd", "data"),
        "total": payload.get("total", 0),
        "today": payload.get("today", 0),
        "active": payload.get("active", False),
        "activeTool": payload.get("activeTool", ""),
        "night": payload.get("night", False),
        "tools": [
            {k: v for k, v in t.items() if k not in ("contextSource", "week")}
            for t in payload.get("tools", [])
        ],
        "models": payload.get("models", [])[:3],
        "alerts": payload.get("alerts", []),
    }


def find_serial_port(preferred: str | None) -> str | None:
    if preferred:
        return preferred
    candidates = sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))
    return candidates[0] if candidates else None


def open_serial(port: str):
    import serial
    ser = serial.Serial(port, BAUD, timeout=1)
    time.sleep(1.8)  # ESP8266 reseta ao abrir a porta
    ser.reset_input_buffer()
    return ser


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="Buddy Agent - tokens de IA para o ESP8266")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="porta do servidor HTTP")
    ap.add_argument("--interval", type=float, default=REFRESH_INTERVAL)
    ap.add_argument("--once", action="store_true", help="coleta uma vez, imprime e sai")
    ap.add_argument("--dry-run", action="store_true", help="so imprime o payload")
    ap.add_argument("--serial", action="store_true", help="tambem empurra via cabo USB")
    ap.add_argument("--serial-port", help="porta serial (auto-detect se omitido)")
    args = ap.parse_args()

    installed = detect_tools()
    found = [k for k, v in installed.items() if v]
    log(f"CLIs detectados: {', '.join(found) or 'nenhum'}")
    if not found:
        log("nenhum CLI encontrado - nada a mostrar")
        return 1

    state = load_state()
    BuddyHandler.state = state

    if args.once or args.dry_run:
        payload = collect(installed, state)
        save_state(state)
        log(json.dumps(payload))
        return 0

    httpd = ThreadingHTTPServer(("0.0.0.0", args.port), BuddyHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=broadcast_loop, args=(args.port,), daemon=True).start()
    log(f"servindo http://0.0.0.0:{args.port}/data (ESP busca aqui)")
    if not load_token():
        log("aviso: POST /alert sem token (crie agent/.buddy_token ou defina BUDDY_TOKEN para exigir credencial)")

    ser = None
    while True:
        payload = collect(installed, state)
        save_state(state)
        BuddyHandler.payload = json.dumps(payload, separators=(",", ":")).encode()
        tools_str = ", ".join(f"{t['id']}={t['total']}" for t in payload["tools"])
        log(f"atualizado: total={payload['total']} hoje={payload['today']} | {tools_str}")

        if args.serial:
            if ser is None or not ser.is_open:
                port = find_serial_port(args.serial_port)
                if port is None:
                    log("nenhuma porta serial, tentando de novo em 5s")
                else:
                    try:
                        ser = open_serial(port)
                        log(f"serial conectada em {port}")
                    except Exception as e:
                        log(f"falha ao abrir {port}: {e}")
            if ser is not None and ser.is_open:
                try:
                    serial_json = json.dumps(compact_for_serial(payload), separators=(",", ":"))
                    ser.write(serial_json.encode() + b"\n")
                    ser.flush()
                except Exception as e:
                    log(f"erro serial: {e}")
                    try:
                        ser.close()
                    except Exception:
                        pass
                    ser = None

        time.sleep(args.interval)

    return 0


if __name__ == "__main__":
    sys.exit(main())
