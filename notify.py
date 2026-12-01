"""Notificação unificada — WhatsApp (CallMeBot) + ntfy, com retry e prioridade.

Substitui as 4 implementações divergentes de envio que existiam (alerts.py,
cvm_realtime.py, sei_monitor.py, mme_legislacao.py). Envia pros DOIS canais
(redundância): se um falhar, o outro entrega — era fire-and-forget, agora tem
retry + fallback.

Canais (envia em TODOS os configurados, por redundância):
  - ntfy.sh — push direto, INSTANTÂNEO (sempre, topic em NTFY_TOPIC).
  - Telegram — bot, INSTANTÂNEO e grátis, se TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID.
  - WhatsApp via CallMeBot — grátis/pessoal, mas enfileira (~até 1min, beta deles),
    se CALLMEBOT_PHONE + CALLMEBOT_APIKEY.

Env vars:
  NTFY_TOPIC          topic do ntfy (default: utl-mtc-621qmvsd).
  TELEGRAM_BOT_TOKEN  token do bot (@BotFather). Sem ele, pula Telegram.
  TELEGRAM_CHAT_ID    seu chat id (veja getUpdates). Sem ele, pula Telegram.
  CALLMEBOT_PHONE     número com DDI, ex: +5511999998888. Sem ele, pula WhatsApp.
  CALLMEBOT_APIKEY    a APIKEY que o CallMeBot devolve na ativação.

CallMeBot tem rate-limit (free, ~1 msg a cada poucos segundos) — ok pro volume
normal de alertas (0-3/run); o retry com backoff cobre throttle eventual.
"""
import os
import sys
import time
import urllib.parse

import requests

NTFY_BASE = "https://ntfy.sh"
DEFAULT_NTFY_TOPIC = "utl-mtc-621qmvsd"
CALLMEBOT_URL = "https://api.callmebot.com/whatsapp.php"

# nome de prioridade → nível do ntfy (1=min … 5=urgent/max)
_NTFY_PRIORITY = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


def _ntfy_topic() -> str:
    return os.environ.get("NTFY_TOPIC") or DEFAULT_NTFY_TOPIC


def _send_ntfy(title, message, click=None, priority="default", tags=None, retries=2) -> bool:
    """POST JSON (suporta UTF-8 no título). Retry com backoff curto."""
    payload = {
        "topic": _ntfy_topic(),
        "title": title,
        "message": message,
        "priority": _NTFY_PRIORITY.get(priority, 3),
    }
    if click:
        payload["click"] = click
    if tags:
        payload["tags"] = tags
    for attempt in range(retries):
        try:
            r = requests.post(NTFY_BASE, json=payload, timeout=10)
            if r.status_code == 200:
                return True
            print(f"[notify/ntfy] HTTP {r.status_code} (tentativa {attempt+1})", file=sys.stderr)
        except Exception as e:
            print(f"[notify/ntfy] tentativa {attempt+1} falhou: {e}", file=sys.stderr)
        time.sleep(1.5 * (attempt + 1))
    return False


def _send_whatsapp(title, message, click=None, retries=2) -> bool:
    """WhatsApp via CallMeBot. No-op silencioso se não configurado (ntfy cobre)."""
    phone = os.environ.get("CALLMEBOT_PHONE", "").strip()
    apikey = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    if not phone or not apikey:
        return False
    # WhatsApp não tem campo de link separado — junta título+corpo+link no texto.
    text = f"{title}\n{message}"
    if click:
        text += f"\n{click}"
    url = CALLMEBOT_URL + "?" + urllib.parse.urlencode(
        {"phone": phone, "text": text, "apikey": apikey}
    )
    for attempt in range(retries):
        try:
            r = requests.get(url, timeout=15)
            body = (r.text or "").lower()
            # CallMeBot devolve 200 mesmo em alguns erros — checa o corpo.
            if r.status_code == 200 and "error" not in body[:120] and "apikey" not in body[:120]:
                return True
            print(f"[notify/whatsapp] resposta inesperada (tentativa {attempt+1}): {body[:80]}", file=sys.stderr)
        except Exception as e:
            print(f"[notify/whatsapp] tentativa {attempt+1} falhou: {e}", file=sys.stderr)
        time.sleep(2 * (attempt + 1))
    return False


def _chat_ids(env: str) -> list:
    return [c.strip() for c in os.environ.get(env, "").split(",") if c.strip()]


def _send_telegram(title, message, click=None, retries=2, env="TELEGRAM_CHAT_ID", pular=()) -> bool:
    """Telegram Bot API — INSTANTÂNEO e grátis. No-op se não configurado.
    TELEGRAM_CHAT_ID aceita VÁRIOS destinos separados por vírgula (ex.: seu
    privado + um grupo com colegas, ou vários ids). Retorna True se ao menos um
    destino recebeu. env/pular: o canal do time (TELEGRAM_TEAM_CHAT_ID), sem
    repetir quem já recebeu pelo TELEGRAM_CHAT_ID."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = [c for c in _chat_ids(env) if c not in set(pular)]
    if not token or not chat_ids:
        return False
    text = f"{title}\n{message}"
    if click:
        text += f"\n{click}"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    any_ok = False
    for chat_id in chat_ids:
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        for attempt in range(retries):
            try:
                r = requests.post(url, json=payload, timeout=10)
                if r.status_code == 200:
                    any_ok = True
                    break
                print(f"[notify/telegram] chat {chat_id} HTTP {r.status_code}: {(r.text or '')[:100]}", file=sys.stderr)
            except Exception as e:
                print(f"[notify/telegram] chat {chat_id} tentativa {attempt+1}: {e}", file=sys.stderr)
            time.sleep(1.5 * (attempt + 1))
    return any_ok


def send_telegram_privado(title, message, click=None, retries=3) -> bool:
    """SÓ o Telegram do dono, título em negrito (DOU, a pedido em 01/12/2026): sem
    ntfy, WhatsApp, grupo ou canal. Grupos e canais têm chat id negativo e são
    pulados mesmo que estejam no TELEGRAM_CHAT_ID. Respeita o limite de envio
    (429/retry_after): um dia cheio manda dezenas de mensagens em sequência."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = [c for c in _chat_ids("TELEGRAM_CHAT_ID") if not c.startswith(("-", "@"))]
    if not token or not chat_ids:
        print("::warning::Telegram privado: sem token ou sem chat privado no TELEGRAM_CHAT_ID")
        return False
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = f"<b>{esc(title)}</b>\n{esc(message)}"
    if click:
        text += f"\n{esc(click)}"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    any_ok = False
    for chat_id in chat_ids:
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        for attempt in range(retries):
            espera = 1.5 * (attempt + 1)
            try:
                r = requests.post(url, json=payload, timeout=10)
                if r.status_code == 200:
                    any_ok = True
                    break
                if r.status_code == 429:
                    espera = min(60, int((r.json().get("parameters") or {}).get("retry_after", 5)) + 1)
                print(f"[notify/telegram] privado HTTP {r.status_code}: {(r.text or '')[:100]}", file=sys.stderr)
            except Exception as e:
                # sem str(e): a URL do erro de conexão traz o token do bot
                print(f"[notify/telegram] privado tentativa {attempt+1}: {type(e).__name__}", file=sys.stderr)
            time.sleep(espera)
    time.sleep(1.1)  # ~1 msg/s por chat
    return any_ok


def _wa_clean(s: str) -> str:
    """Sanitiza variável de template do WhatsApp (Meta proíbe newline/tab/4+ espaços)."""
    return " ".join((s or "").split())[:1000]


def _send_whatsapp_cloud(title, message, click=None, retries=2) -> bool:
    """WhatsApp via Cloud API OFICIAL da Meta (template aprovado) — pra TIME, sem
    risco de ban, near-real-time. Usado SÓ nos alertas que pedirem (FR/Comunicado).
    No-op se não configurado.

    Template esperado: body com UMA variável {{1}}. Ex.: "🔔 *Alerta CVM*\\n{{1}}".
    O texto+link entram em {{1}} (WhatsApp auto-linka a URL).

    Env: WHATSAPP_TOKEN (permanente), WHATSAPP_PHONE_ID, WHATSAPP_RECIPIENTS
    (números com DDI, vírgula), WHATSAPP_TEMPLATE (nome, default 'alerta_cvm'),
    WHATSAPP_TEMPLATE_LANG (default 'pt_BR'), WHATSAPP_API_VERSION (default v21.0)."""
    token = os.environ.get("WHATSAPP_TOKEN", "").strip()
    phone_id = os.environ.get("WHATSAPP_PHONE_ID", "").strip()
    recipients = [r.strip() for r in os.environ.get("WHATSAPP_RECIPIENTS", "").split(",") if r.strip()]
    if not token or not phone_id or not recipients:
        return False
    template = os.environ.get("WHATSAPP_TEMPLATE", "alerta_cvm").strip()
    lang = os.environ.get("WHATSAPP_TEMPLATE_LANG", "pt_BR").strip()
    ver = os.environ.get("WHATSAPP_API_VERSION", "v21.0").strip()

    text = f"{title} — {message}"
    if click:
        text += f" — {click}"
    components = [{"type": "body", "parameters": [{"type": "text", "text": _wa_clean(text)}]}]
    url = f"https://graph.facebook.com/{ver}/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    any_ok = False
    for to in recipients:
        payload = {"messaging_product": "whatsapp", "to": to, "type": "template",
                   "template": {"name": template, "language": {"code": lang}, "components": components}}
        for attempt in range(retries):
            try:
                r = requests.post(url, json=payload, headers=headers, timeout=15)
                if r.status_code == 200:
                    any_ok = True
                    break
                print(f"[notify/wa-cloud] {to} HTTP {r.status_code}: {(r.text or '')[:180]}", file=sys.stderr)
            except Exception as e:
                print(f"[notify/wa-cloud] {to} tentativa {attempt+1}: {e}", file=sys.stderr)
            time.sleep(1.5 * (attempt + 1))
    return any_ok


def send(title, message, click=None, priority="default", tags=None, wa_cloud=False, equipe=False) -> bool:
    """Envia pros canais configurados, por redundância. Retorna True se PELO
    MENOS UM entregou. Ordem: INSTANTÂNEOS primeiro (ntfy, Telegram), WhatsApp
    (CallMeBot) por último — ele enfileira e atrasa ~até 1min (beta deles).

    wa_cloud=True → também dispara o WhatsApp Cloud API (Meta oficial, p/ TIME).
    Reservado pros alertas que pedirem (FR/Comunicado) — não vai em tudo.
    equipe=True → também manda pro canal do Telegram dos colegas
    (TELEGRAM_TEAM_CHAT_ID). Só os alertas regulatórios (a pedido, 10/11/2026):
    SEI, CP/TS da ANEEL e do MME, ARSESP, ARSAE e Legislação MME. Avisos de
    fonte parada, Top do Dia e CVM ficam só com o dono."""
    nt = _send_ntfy(title, message, click=click, priority=priority, tags=tags)
    tg = _send_telegram(title, message, click=click)
    wa = _send_whatsapp(title, message, click=click)
    wc = _send_whatsapp_cloud(title, message, click=click) if wa_cloud else False
    eq = (_send_telegram(title, message, click=click, env="TELEGRAM_TEAM_CHAT_ID",
                         pular=_chat_ids("TELEGRAM_CHAT_ID")) if equipe else False)
    if not (nt or tg or wa or wc or eq):
        print(f"[notify] FALHA em TODOS os canais: {title!r}", file=sys.stderr)
    return nt or tg or wa or wc or eq
