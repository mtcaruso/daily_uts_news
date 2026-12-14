"""
Digest diário do DOU (seção 1) — atos do MME e ANEEL, exceto ANM/ANP/SNGMTM.
Desde 14/12/2026 a aba DOU (dou_history.json) também recebe os atos da ANP, do
CONFAZ e do CNPE que citam biometano (item["tema"] = "biometano"); o e-mail não.

FONTE (desde 01/12/2026): INLABS (inlabs.py), porque o in.gov.br passou a recusar
robôs. Só o Actions tem a conta: no PC este script não coleta nada (e não escreve
no dou_history.json, que assim tem um escritor só). O dia a dia roda pelo
alerts-loop: `python dou_mme.py --loop`, logo depois do dou_telegram.py.

Modos:
    python dou_mme.py                    # busca data de hoje, envia por email
    python dou_mme.py --date 19-05-2026  # data específica
    python dou_mme.py --dry-run          # imprime no stdout, não envia email
    python dou_mme.py --backfill 30      # popula dou_history.json com últimos 30 dias
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import gemini_util
import inlabs

BRT = ZoneInfo("America/Sao_Paulo")

HISTORY_FILE = Path("dou_history.json")
HISTORY_RETENTION_DAYS = 90
# Cap pra não deixar o DOU monopolizar a cota Gemini compartilhada (4 scrapers,
# mesma chave). Com billing ligado o teto de RPD some, mas o cap segue saudável.
# Cada item leva ~4.2s (rate limit 15 RPM) → 1500 items = ~105 min.
# GHA tem timeout default de 6h, então fica folgado.
MAX_SUMMARIZE_PER_RUN = 200  # era 1500 (outlier grosso): os 4 scrapers dividem a
# MESMA cota Gemini, e um cap de 1500 deixava o DOU comer o dia inteiro sozinho.
# 200 alinha com os pares (news=200, aneel=100, mme=50).
MAX_RERESUME_ATTEMPTS = 3  # qtas vezes re-tentar upgrade LLM de um resumo extrativo

BASE_URL = "https://www.in.gov.br/consulta/-/buscar/dou"
HEADERS = {"User-Agent": "Mozilla/5.0 (dou-mme-digest)"}

# Queries usadas para varrer o dia. Como o DOU não tem filtro nativo por órgão
# via URL, a gente puxa vários termos amplos e depois filtra pela hierarchyStr.
QUERIES = ["ANEEL", "Minas e Energia", "energia elétrica", "leilão energia"]

TARGET_PREFIXES = [
    "ministério de minas e energia",
    "ministerio de minas e energia",
]

# Suborgãos do MME a IGNORAR (mineração e petróleo não interessam).
SUBORG_BLOCKLIST = [
    "agência nacional de mineração",
    "agência nacional do petróleo",
    "secretaria nacional de geologia",
    # Petróleo/gás natural não interessa pro setor de energia elétrica:
    "empresa brasileira de administração de petróleo",
    "pré-sal petróleo",
    "petrobras",
]


def fetch_page(date_str, query, page):
    params = {
        "q": query,
        "s": "do1",
        "exactDate": "personalizado",
        "publishFrom": date_str,
        "publishTo": date_str,
        "delta": 20,
        "currentPage": page,
        "newPage": page,
    }
    # Retry com backoff em 502/503/504 (in.gov.br instável)
    for attempt in range(3):
        try:
            r = requests.get(BASE_URL, params=params, headers=HEADERS, timeout=30)
            if r.status_code in (502, 503, 504):
                wait = 2 ** attempt
                print(f"[fetch_page] {r.status_code} no in.gov.br query={query!r} page={page}, tentativa {attempt + 1}/3, aguardando {wait}s",
                      file=sys.stderr)
                import time as _t
                _t.sleep(wait)
                continue
            r.raise_for_status()
            break
        except requests.RequestException as e:
            if attempt == 2:
                # Última tentativa falhou — retorna vazio em vez de crashar workflow
                print(f"[fetch_page] 3 tentativas falharam pra query={query!r} page={page}: {e}",
                      file=sys.stderr)
                return [], 0
            import time as _t
            _t.sleep(2 ** attempt)
    else:
        return [], 0

    m = re.search(
        r'_BuscaDouPortlet_params"[^>]*>\s*(\{.*?\})\s*</script>',
        r.text,
        re.DOTALL,
    )
    if not m:
        return [], 0
    data = json.loads(m.group(1))
    tp_match = re.search(r"totalPages\s*:\s*(\d+)", r.text)
    total_pages = int(tp_match.group(1)) if tp_match else 1
    return data.get("jsonArray", []), total_pages


def fetch_all(date_str, query):
    hits, total_pages = fetch_page(date_str, query, 1)
    out = list(hits)
    for p in range(2, total_pages + 1):
        more, _ = fetch_page(date_str, query, p)
        out.extend(more)
    return out


def sub_org(hit):
    lst = hit.get("hierarchyList") or []
    return lst[1] if len(lst) > 1 else "(sem subórgão)"


def is_mme(hit):
    h = (hit.get("hierarchyStr") or "").lower()
    if not any(h.startswith(p) for p in TARGET_PREFIXES):
        return False
    sub = sub_org(hit).lower()
    return not any(b in sub for b in SUBORG_BLOCKLIST)


def link_for(hit):
    return hit.get("link") or f"https://www.in.gov.br/web/dou/-/{hit['urlTitle']}"


_PARA_RE = re.compile(
    r'<p class="dou-paragraph"[^>]*>(.*?)</p>', re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
SUMMARY_MAX = 280


def fetch_summary(url):
    """Pega o 2º parágrafo do ato (1º é sempre o preâmbulo) e trunca."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
    except requests.RequestException:
        return ""
    paras = []
    for m in _PARA_RE.finditer(r.text):
        text = _WS_RE.sub(" ", unescape(_TAG_RE.sub("", m.group(1)))).strip()
        if text:
            paras.append(text)
    if len(paras) < 2:
        return paras[0][:SUMMARY_MAX] if paras else ""
    body = paras[1]
    if len(body) <= SUMMARY_MAX:
        return body
    cut = body.rfind(" ", 0, SUMMARY_MAX)
    return body[: cut if cut > 0 else SUMMARY_MAX].rstrip(",;:.") + "…"


# ============== INLABS → formato do histórico ==============

_OBJETO_RE = re.compile(r"Objeto\s*:\s*(.+?)(?:\s*A\s+íntegra|\n\n|$)", re.IGNORECASE | re.DOTALL)
PREFIXO_INLABS = "inlabs-"


def hit_do_ato(ato):
    """Ato do INLABS no formato que o resto do código (histórico, e-mail) espera."""
    import dou_telegram  # tardio: só para o trecho()

    dia = datetime.strptime(ato["data"], "%d/%m/%Y")
    m = _OBJETO_RE.search(ato["texto"])
    return {
        "urlTitle": PREFIXO_INLABS + ato["id"],
        "title": ato["titulo"],
        "pubDate": ato["data"],
        "displayDate": dia.strftime("%Y%m%d000000"),
        "artType": ato["tipo"],
        "hierarchyStr": ato["orgao"],
        "hierarchyList": ato["orgao"].split("/"),
        # Só a parte decisória: o texto inteiro de 90 dias daria ~12 MB de histórico.
        "content": dou_telegram.trecho(ato, 700),
        "objeto": re.sub(r"\s+", " ", m.group(1)).strip()[:1500] if m else "",
        "link": ato["link"],
        "summary": dou_telegram.trecho(ato, SUMMARY_MAX),  # e-mail: texto original, sem LLM
        **({"tema": "biometano"} if ato.get("biometano") else {}),
    }


def e_mme(ato):
    """Ato do MME/ANEEL (os de sempre); o resto veio pela regra do biometano."""
    return is_mme({"hierarchyStr": ato["orgao"], "hierarchyList": ato["orgao"].split("/")})


def atos_inlabs(dia, s=None):
    """Atos do MME/ANEEL do dia (datetime.date): Seção 1 e edição extra."""
    s, atos = s or inlabs.login(), []
    for secao in ("DO1", "DO1E"):
        z = inlabs.baixar(s, dia.isoformat(), secao)
        atos += inlabs.parse_zip(z) if z else []
    return atos


def collect(date_str, with_summary=True):
    if inlabs.configurado():
        return [hit_do_ato(a) for a in atos_inlabs(datetime.strptime(date_str, "%d-%m-%Y").date())]
    seen = {}
    for q in QUERIES:
        for h in fetch_all(date_str, q):
            seen.setdefault(h["urlTitle"], h)
    hits = [h for h in seen.values() if is_mme(h)]
    if with_summary:
        for h in hits:
            h["summary"] = fetch_summary(link_for(h))
    return hits


def group_by_sub(hits):
    by_sub = {}
    for h in hits:
        by_sub.setdefault(sub_org(h), []).append(h)
    return by_sub


# Taxonomia espelhando atosoficiais.com.br/aneel:
# "Atos" = decisões regulatórias (resoluções, despachos, portarias, instruções).
# "Outros Atos" = avisos, editais, extratos de contrato, leilões.
# Ordem importa: padrões mais específicos primeiro pra match correto.
ACT_TYPES_ATOS = [
    ("Resolução Normativa",     ("RESOLUÇÃO NORMATIVA", "RESOLUCAO NORMATIVA")),
    ("Resolução Autorizativa",  ("RESOLUÇÃO AUTORIZATIVA", "RESOLUCAO AUTORIZATIVA")),
    ("Resolução Homologatória", ("RESOLUÇÃO HOMOLOGATÓRIA", "RESOLUCAO HOMOLOGATORIA")),
    ("Resolução Conjunta",      ("RESOLUÇÃO CONJUNTA", "RESOLUCAO CONJUNTA")),
    ("Resolução",               ("RESOLUÇÃO", "RESOLUCAO")),  # fallback genérico
    ("Portaria Conjunta",       ("PORTARIA CONJUNTA",)),
    ("Portaria",                ("PORTARIA",)),
    ("Instrução Administrativa", ("INSTRUÇÃO ADMINISTRATIVA", "INSTRUCAO ADMINISTRATIVA")),
    ("Despacho",                ("DESPACHO",)),
]
ACT_TYPES_OUTROS = [
    ("Aviso de Audiência Pública",   ("AVISO DE AUDIÊNCIA PÚBLICA", "AVISO DE AUDIENCIA PUBLICA")),
    ("Aviso de Consulta Pública",    ("AVISO DE CONSULTA PÚBLICA", "AVISO DE CONSULTA PUBLICA")),
    ("Aviso de Tomada de Subsídios", ("AVISO DE TOMADA DE SUBSÍDIOS", "AVISO DE TOMADA DE SUBSIDIOS")),
    ("Avisos",                       ("AVISO",)),  # catch-all p/ avisos genéricos
    ("Comunicado",                   ("COMUNICADO",)),
    ("Edital",                       ("EDITAL",)),
    ("Leilão",                       ("LEILÃO", "LEILAO")),
    # Extratos: mais específicos primeiro
    ("Extrato de Contrato de Concessão de Distribuição",
     ("EXTRATO DE CONTRATO DE CONCESSÃO DE DISTRIBUIÇÃO", "EXTRATO DE CONTRATO DE CONCESSAO DE DISTRIBUICAO")),
    ("Extrato de Contrato de Concessão de Geração",
     ("EXTRATO DE CONTRATO DE CONCESSÃO DE GERAÇÃO", "EXTRATO DE CONTRATO DE CONCESSAO DE GERACAO")),
    ("Extrato de Contrato de Concessão de Transmissão",
     ("EXTRATO DE CONTRATO DE CONCESSÃO DE TRANSMISSÃO", "EXTRATO DE CONTRATO DE CONCESSAO DE TRANSMISSAO")),
    ("Extrato de Contrato de Concessão de Uso de Bem Público",
     ("EXTRATO DE CONTRATO DE CONCESSÃO DE USO DE BEM PÚBLICO", "EXTRATO DE CONTRATO DE CONCESSAO DE USO DE BEM PUBLICO")),
    ("Extrato de Contrato de Concessão",
     ("EXTRATO DE CONTRATO DE CONCESSÃO", "EXTRATO DE CONTRATO DE CONCESSAO")),
    ("Extrato de Contrato de Metas",      ("EXTRATO DE CONTRATO DE METAS",)),
    ("Extrato de Contrato de Permissão",
     ("EXTRATO DE CONTRATO DE PERMISSÃO", "EXTRATO DE CONTRATO DE PERMISSAO")),
    ("Extrato de Contrato MME",           ("EXTRATO DE CONTRATO MME",)),
    ("Extrato de Contrato",               ("EXTRATO DE CONTRATO",)),
    ("Extrato de Acordo de Cooperação Técnica",
     ("EXTRATO DE ACORDO DE COOPERAÇÃO TÉCNICA", "EXTRATO DE ACORDO DE COOPERACAO TECNICA")),
    ("Extrato de Carta-Contrato",
     ("EXTRATO DE CARTA-CONTRATO", "EXTRATO DE CARTA CONTRATO")),
    ("Extrato de Comodato",               ("EXTRATO DE COMODATO",)),
]
ATOS_ORDER = [t for t, _ in ACT_TYPES_ATOS]
OUTROS_ORDER = [t for t, _ in ACT_TYPES_OUTROS] + ["Outro"]


def classify(hit):
    """Returns (top_bucket, act_type). Default: ('Outros Atos', 'Outro')."""
    title = (hit.get("title") or "").upper()
    for label, prefixes in ACT_TYPES_ATOS:
        if any(title.startswith(p) for p in prefixes):
            return "Atos", label
    for label, prefixes in ACT_TYPES_OUTROS:
        if any(title.startswith(p) for p in prefixes):
            return "Outros Atos", label
    return "Outros Atos", "Outro"


def source_of(hit):
    sub = sub_org(hit)
    if "Agência Nacional de Energia Elétrica" in sub:
        return "ANEEL"
    return "MME"


def group_by_taxonomy(hits):
    """{source: {bucket: {type: [hits]}}} preservando ordem das listas-mestre."""
    tree = {}
    for h in hits:
        src = source_of(h)
        bucket, atype = classify(h)
        tree.setdefault(src, {}).setdefault(bucket, {}).setdefault(atype, []).append(h)
    return tree


def _ordered_types(bucket):
    return ATOS_ORDER if bucket == "Atos" else OUTROS_ORDER


def _iter_sources(tree):
    # ANEEL primeiro, depois MME, depois qualquer outro em ordem alfabética.
    priority = {"ANEEL": 0, "MME": 1}
    return sorted(tree.keys(), key=lambda s: (priority.get(s, 9), s))


def render_text(tree, date_str):
    total = sum(
        len(hits)
        for buckets in tree.values()
        for types in buckets.values()
        for hits in types.values()
    )
    out = [
        f"=== DOU {date_str} — Seção 1 — MME + ANEEL ===",
        f"Total: {total} atos\n",
    ]
    for src in _iter_sources(tree):
        buckets = tree[src]
        for bucket in ("Atos", "Outros Atos"):
            if bucket not in buckets:
                continue
            types = buckets[bucket]
            bucket_count = sum(len(v) for v in types.values())
            out.append(f"━━ {src} — {bucket}  ({bucket_count}) ━━")
            for tlabel in _ordered_types(bucket):
                if tlabel not in types:
                    continue
                items = types[tlabel]
                out.append(f"  ## {tlabel}  ({len(items)})")
                for h in items:
                    tail = h["hierarchyList"][2:] if len(h["hierarchyList"]) > 2 else []
                    out.append(f"    - {h['title']}")
                    if tail:
                        out.append(f"      [{' / '.join(tail)}]")
                    if h.get("summary"):
                        out.append(f"      {h['summary']}")
                    out.append(f"      {link_for(h)}")
                out.append("")
    return "\n".join(out)


def _render_item_html(h):
    tail = h["hierarchyList"][2:] if len(h["hierarchyList"]) > 2 else []
    tail_html = (
        f'<div style="color:#888;font-size:12px;margin:2px 0 0">'
        f'{" / ".join(tail)}</div>'
        if tail
        else ""
    )
    summary_html = (
        f'<div style="color:#444;font-size:13px;margin:4px 0 0;'
        f'line-height:1.45">{h["summary"]}</div>'
        if h.get("summary")
        else ""
    )
    return (
        f'<li style="margin-bottom:14px">'
        f'<a href="{link_for(h)}" '
        f'style="color:#1a73e8;text-decoration:none">{h["title"]}</a>'
        f"{tail_html}{summary_html}</li>"
    )


def render_html(tree, date_str):
    total = sum(
        len(hits)
        for buckets in tree.values()
        for types in buckets.values()
        for hits in types.values()
    )
    sections = []
    for src in _iter_sources(tree):
        buckets = tree[src]
        for bucket in ("Atos", "Outros Atos"):
            if bucket not in buckets:
                continue
            types = buckets[bucket]
            bucket_count = sum(len(v) for v in types.values())
            type_blocks = []
            for tlabel in _ordered_types(bucket):
                if tlabel not in types:
                    continue
                items = types[tlabel]
                rows = "".join(_render_item_html(h) for h in items)
                type_blocks.append(
                    f'<h4 style="margin:18px 0 6px;color:#333;'
                    f'font-size:14px;font-weight:600">{tlabel} '
                    f'<span style="color:#888;font-weight:normal;font-size:0.9em">'
                    f"({len(items)})</span></h4>"
                    f'<ul style="padding-left:18px;line-height:1.4;margin:0">{rows}</ul>'
                )
            sections.append(
                f'<h2 style="margin:32px 0 4px;border-bottom:2px solid #1a73e8;'
                f'padding-bottom:4px;color:#1a73e8;font-size:17px">'
                f"{src} &mdash; {bucket} "
                f'<span style="color:#888;font-weight:normal;font-size:0.85em">'
                f"({bucket_count})</span></h2>"
                f"{''.join(type_blocks)}"
            )
    body = (
        "\n".join(sections)
        if sections
        else '<p style="color:#888">Nenhum ato do MME/ANEEL publicado hoje.</p>'
    )
    return f"""<!doctype html>
<html><body style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;max-width:680px;margin:auto;color:#222;padding:16px">
<h1 style="font-size:20px;margin:0 0 4px">DOU MME/ANEEL &mdash; {date_str}</h1>
<p style="color:#666;font-size:13px;margin:0">{total} atos publicados hoje na Se&ccedil;&atilde;o 1.</p>
{body}
<hr style="margin-top:32px;border:none;border-top:1px solid #eee">
<p style="color:#aaa;font-size:11px">Fonte: Imprensa Nacional &mdash; in.gov.br</p>
</body></html>"""


def send_email(subject, html):
    api_key = os.environ["RESEND_API_KEY"]
    to_addr = os.environ["DIGEST_TO"]
    from_addr = os.environ.get("DIGEST_FROM") or "DOU Digest <onboarding@resend.dev>"
    r = requests.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"from": from_addr, "to": [to_addr], "subject": subject, "html": html},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _clean_content(html_content):
    """Strip HTML tags do snippet do DOU."""
    text = re.sub(r"<[^>]+>", "", html_content or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


_GEMINI_CLIENT = None


def _fetch_full_dou(link: str, max_retries: int = 3) -> tuple[str, str]:
    """
    Fetcha página DOU em in.gov.br e retorna (texto_completo, objeto).
    Faz retry com backoff exponencial em caso de 502/503/timeout do in.gov.br.
    Retorna ("", "") se todas as tentativas falharem.
    """
    if not link:
        return "", ""

    import trafilatura
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "pt-BR,pt;q=0.9",
    }

    for attempt in range(max_retries):
        try:
            r = requests.get(link, headers=headers, timeout=20)
            if r.status_code in (502, 503, 504):
                # in.gov.br instabilidade — retry com backoff
                wait = 2 ** attempt  # 1, 2, 4 segundos
                print(f"[fetch_full] {r.status_code} no in.gov.br, tentativa {attempt + 1}/{max_retries}, aguardando {wait}s",
                      file=sys.stderr)
                time.sleep(wait)
                continue
            # A página de bloqueio do in.gov.br vem com HTTP 200: sem isto, "The requested
            # URL was rejected" virava o texto do ato e o Gemini inventava o resumo.
            if r.status_code != 200 or b"Request Rejected" in r.content[:2000]:
                return "", ""
            text = trafilatura.extract(r.content, favor_recall=True, include_comments=False)
            if not text:
                return "", ""
            m = re.search(
                r"Objeto\s*:\s*(.+?)(?:\s*A\s+íntegra|\n\n|$)",
                text,
                re.IGNORECASE | re.DOTALL,
            )
            objeto = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
            return text[:8000], objeto
        except requests.RequestException as e:
            wait = 2 ** attempt
            print(f"[fetch_full] {type(e).__name__}: {e}, tentativa {attempt + 1}/{max_retries}, aguardando {wait}s",
                  file=sys.stderr)
            time.sleep(wait)
            continue
        except Exception as e:
            print(f"[fetch_full] erro: {e}", file=sys.stderr)
            return "", ""

    print(f"[fetch_full] {max_retries} tentativas falharam pra {link[:60]}", file=sys.stderr)
    return "", ""


def _gemini_client():
    """Lazy init do cliente Gemini. Retorna None se chave não estiver setada."""
    global _GEMINI_CLIENT
    if _GEMINI_CLIENT is not None:
        return _GEMINI_CLIENT
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    try:
        from google import genai
        _GEMINI_CLIENT = genai.Client(api_key=api_key)
        return _GEMINI_CLIENT
    except Exception as e:
        print(f"[gemini] init falhou: {e}", file=sys.stderr)
        return None


def _strip_dou_boilerplate(text: str) -> str:
    """Corta o ruído do começo do texto do DOU (cabeçalho de publicação +
    redirecionamento 'A íntegra...') e começa na parte substantiva. Prioridade:
    'Decisão:' > 'Interessados:' > tipo do ato (DESPACHO/PORTARIA/...)."""
    if not text:
        return ""
    t = " ".join(text.split())
    # 1) Começa em 'Decisão:' ou 'Interessados:' se existirem (mais informativo)
    for kw in (r"Decis[ãa]o\s*:", r"Interessad[oa]s?\s*:"):
        m = re.search(kw, t, flags=re.IGNORECASE)
        if m:
            return t[m.start():].strip()
    # 2) Senão, começa no tipo do ato (corta cabeçalho + redirecionamento antes)
    m = re.search(
        r"\b(?:DESPACHO|PORTARIA|RESOLU[ÇC][ÃA]O|ATO|EXTRATO|AVISO|RETIFICA[ÇC][ÃA]O)\b",
        t, flags=re.IGNORECASE,
    )
    if m:
        return t[m.start():].strip()
    return t.strip()


def _summarize_dou_act(title, body, objeto=""):
    """
    Resume um ato em 2-3 frases usando Gemini (via gemini_util — throttle,
    backoff, circuit breaker pra free tier). Levanta GeminiCircuitOpen se
    créditos/quota esgotarem (caller aplica fallback). Retorna None em erro pontual.
    """
    objeto_hint = (
        f"\nObjeto declarado: {objeto}\n"
        if objeto else ""
    )
    prompt = (
        "Você é um analista do setor brasileiro de utilities (energia elétrica e saneamento) "
        "resumindo atos do DOU pra um colega que precisa decidir rápido se o ato merece atenção.\n\n"
        "REGRAS:\n"
        "- Resuma em 2-3 frases EM PORTUGUÊS BRASILEIRO.\n"
        "- Diga COM CLAREZA o que foi decidido/autorizado/homologado/aplicado/cancelado.\n"
        "- Cite EMPRESAS, USINAS, PROJETOS, VALORES e DATAS específicas (não 'algo').\n"
        "- Use o trecho 'Objeto:' como guia principal se aparecer.\n"
        "- PULE boilerplate jurídico ('no uso de suas atribuições', 'considerando os autos', etc.).\n"
        "- Se houver dados sobre EMPRESAS DO SETOR REGULADO (transmissoras, distribuidoras, "
        "geradoras, saneamento), destaque o nome.\n"
        "- Se for ato administrativo genérico (recurso, exigência, etc.) que NÃO tem impacto "
        "material, diga apenas 'Recurso administrativo de [empresa] sobre [processo]'.\n\n"
        f"Título: {title}\n{objeto_hint}"
        f"\nTexto completo:\n{body}\n\n"
        "Resumo (2-3 frases descritivas):"
    )
    return gemini_util.generate(prompt, max_output_tokens=600)


def _save_history(history):
    """Persiste o histórico no arquivo JSON."""
    history["last_updated"] = inlabs.agora().isoformat()
    HISTORY_FILE.write_text(
        json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def summarize_pending_history(limit=MAX_SUMMARIZE_PER_RUN):
    """
    Adiciona campo 'summary' aos items que ainda não têm. Cap pra controlar quota.
    Salva incremental a cada 25 items pra não perder progresso em caso de crash/timeout.
    Para imediatamente se detectar 5 erros consecutivos (provável quota hit).
    """
    if not HISTORY_FILE.exists():
        return 0
    if not _gemini_client():
        print("[summarize] GEMINI_API_KEY não definido — pulando", file=sys.stderr)
        return 0

    history = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    # Items pendentes: APENAS sem summary.
    # (Bug anterior: condição "or not i.get('objeto')" re-processava todo run
    # os items antigos que nunca tiveram objeto extraído com sucesso — 374
    # items rodavam em loop, gastando tempo + quota Gemini.)
    # Pendentes: sem summary, OU summary extrativo (fallback de Gemini indisponível)
    # → re-resume com LLM quando créditos/quota voltam.
    # Extractive vira "good enough" e CONGELA após MAX_RERESUME_ATTEMPTS upgrades
    # tentados — antes, os ~53 extractive eram re-resumidos em TODO run (2x/dia),
    # vazando cota sem nunca virar LLM quando o Gemini seguia indisponível.
    pending = [
        i for i in history["items"]
        if not str(i.get("id", "")).startswith(PREFIXO_INLABS)  # esses têm caminho próprio (resumir_atos)
        and (not i.get("summary")
             or (i.get("summary_source") == "extractive"
                 and int(i.get("reresume_attempts") or 0) < MAX_RERESUME_ATTEMPTS))
    ]
    if not pending:
        print("[summarize] tudo em dia", file=sys.stderr)
        return 0

    target = pending[:limit]
    print(f"[summarize] {len(target)}/{len(pending)} pendentes nessa rodada", file=sys.stderr)

    done = 0
    consecutive_failures = 0
    SAVE_EVERY = 25
    MAX_CONSECUTIVE_FAILURES = 15  # tolera mais (in.gov.br tem 502 esporádicos)

    for i, item in enumerate(target, 1):
        # 1. Fetch full text + extract Objeto (sempre faz, não custa quota Gemini)
        full_text, objeto = _fetch_full_dou(item.get("link", ""))
        if objeto:
            item["objeto"] = objeto

        # 2. Summarize usando texto completo (muito melhor que snippet boilerplate)
        body_for_summary = full_text or item.get("content", "")
        summary_source = "llm"
        try:
            summary = _summarize_dou_act(item["title"], body_for_summary, objeto or item.get("objeto", ""))
        except gemini_util.GeminiCircuitOpen:
            # Gemini indisponível (créditos/quota) — degrada pra extrativo.
            # Usa fonte LIMPA (objeto > content), não o full_text da página ao vivo
            # (que começa com boilerplate "Diário Oficial... Órgão:..."). E remove
            # prefixos de redirecionamento, pra pegar "Interessados:/Decisão:".
            clean = objeto or item.get("objeto") or _strip_dou_boilerplate(
                item.get("content", "") or body_for_summary
            )
            summary = gemini_util.extractive_summary(clean)
            summary_source = "extractive" if summary else "llm"

        if summary:
            item["summary"] = summary
            if summary_source == "extractive":
                item["summary_source"] = "extractive"  # re-resume com LLM depois
                item["reresume_attempts"] = int(item.get("reresume_attempts") or 0) + 1
            else:
                item.pop("summary_source", None)  # upgrade: limpa flag se reresumiu
                item.pop("reresume_attempts", None)
            done += 1
            consecutive_failures = 0
            tag = "≈" if summary_source == "extractive" else "✓"
            print(f"  {tag} [{i}/{len(target)}] {summary[:80]}", file=sys.stderr)
        else:
            consecutive_failures += 1
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                print(
                    f"[summarize] {MAX_CONSECUTIVE_FAILURES} falhas consecutivas — parando.",
                    file=sys.stderr,
                )
                break
        # Save incremental
        if i % SAVE_EVERY == 0:
            _save_history(history)
            print(f"[summarize] checkpoint salvo ({done} resumos até agora)", file=sys.stderr)
        # gemini_util já faz throttle (~4.5s) respeitando RPM; só um respiro pro fetch
        time.sleep(0.3)

    # Save final
    _save_history(history)
    print(f"[summarize] {done} resumos gerados nessa rodada", file=sys.stderr)
    return done


def _carrega_history():
    if HISTORY_FILE.exists():
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    return {"last_updated": None, "items": []}


def _chave_titulo(title, pub):
    """Mesmo ato vindo das duas fontes (in.gov.br até 25/11, INLABS depois): id
    diferente, título e data iguais. Título sem número (RETIFICAÇÃO) não serve."""
    t = re.sub(r"[^a-z0-9à-ú]+", "", re.sub(r"<[^>]+>", "", title or "").lower())
    return (t, pub) if re.search(r"\d", t) else None


def mescla(history, hits):
    """Mescla hits no histórico (em memória). Dedupe por id e por título+data; poda
    > N dias. Retorna (novos, podados)."""
    ids = {i["id"] for i in history["items"]}
    # Só contra itens do in.gov.br: no INLABS, dois atos distintos podem ter o mesmo
    # título no mesmo dia ("DESPACHO DE 25 DE SETEMBRO DE 2026" saiu 2x em 2026).
    chaves = {_chave_titulo(i.get("title"), i.get("pubDate")) for i in history["items"]
              if not str(i["id"]).startswith(PREFIXO_INLABS)}
    added = 0
    for hit in hits:
        id_ = (hit.get("urlTitle") or "").strip()
        chave = _chave_titulo(hit.get("title"), hit.get("pubDate"))
        if not id_ or id_ in ids or (chave and chave in chaves):
            continue
        hl = hit.get("hierarchyList", [])
        item = {
            "id": id_,
            "title": hit.get("title", ""),
            "pubDate": hit.get("pubDate", ""),
            "displayDate": hit.get("displayDate", ""),
            "artType": hit.get("artType", ""),
            "orgao": hl[1] if len(hl) > 1 else (hl[0] if hl else ""),
            "hierarchy": hit.get("hierarchyStr", ""),
            "content": _clean_content(hit.get("content", "")),
            "link": link_for(hit),
        }
        if hit.get("objeto"):
            item["objeto"] = hit["objeto"]
        if hit.get("tema"):
            item["tema"] = hit["tema"]
        history["items"].append(item)
        ids.add(id_)
        added += 1

    cutoff = (datetime.now() - timedelta(days=HISTORY_RETENTION_DAYS)).strftime("%Y%m%d000000")
    before = len(history["items"])
    history["items"] = [i for i in history["items"] if i.get("displayDate", "0") >= cutoff]
    history["items"].sort(key=lambda i: i.get("displayDate", "0"), reverse=True)
    return added, before - len(history["items"])


def update_history(hits):
    history = _carrega_history()
    added, pruned = mescla(history, hits)
    if added or pruned:
        _save_history(history)
    print(f"[history] +{added} novos, -{pruned} antigos, total {len(history['items'])}", file=sys.stderr)
    return added


def resumir_atos(history, atos, limite, prontos=None, so=None):
    """Preenche o resumo dos itens do INLABS ainda sem resumo, com a trava do
    dou_telegram (número, nome e decisão têm que estar no texto do ato). prontos =
    resumos já feitos no Telegram; so = ids que podem ser gerados agora."""
    import dou_telegram

    por_id = {PREFIXO_INLABS + a["id"]: a for a in atos}
    feitos = gerados = 0
    for item in history["items"]:
        ato = por_id.get(item["id"])
        if not ato or item.get("summary"):
            continue
        r = (prontos or {}).get(ato["id"])
        if not r:
            if gerados >= limite or (so is not None and ato["id"] not in so):
                continue
            r = dou_telegram.resumir(ato)
            gerados += 1
        aplica_resumo(item, r)
        feitos += 1
    return feitos


def aplica_resumo(item, r):
    txt, motivo = r
    item["summary"] = txt or "Ato sem texto no XML, ver no link."
    if motivo:  # trecho do ato: já é o definitivo, não re-resumir
        item["summary_source"], item["reresume_attempts"] = "extractive", MAX_RERESUME_ATTEMPTS
    else:
        item.pop("summary_source", None)
        item.pop("reresume_attempts", None)


CURA_GLOB = "cura-????-??-??.json"


def _cura(history, hoje, cobertos):
    """Dia útil recente (hoje inclusive) cujos atos não estão no cache deste elo e
    que precisa deles: sem NENHUM ato no histórico (loop parado, ou o Telegram já
    enviou num elo anterior: o cache morre com o elo) ou com ato ainda sem resumo
    (a fila de resumos, 12 por ciclo, não terminou no elo anterior). No máximo
    1x/hora; só consulta a lista do dia e baixa apenas edição que existe. Os atos
    ficam em .dou_cache/cura-<dia>.json: os ciclos seguintes do elo continuam os
    resumos sem baixar de novo. cobertos = dias ('aaaa-mm-dd') já no cache."""
    com_ato, sem_resumo = set(), set()
    for i in history["items"]:
        dia = i.get("displayDate", "")[:8]
        com_ato.add(dia)
        if i["id"].startswith(PREFIXO_INLABS) and not i.get("summary"):
            sem_resumo.add(dia)
    dias = [d for d in (hoje - timedelta(days=n) for n in range(5))
            if d.weekday() < 5 and d.isoformat() not in cobertos
            and (d.strftime("%Y%m%d") not in com_ato or d.strftime("%Y%m%d") in sem_resumo)]
    if not dias:
        return
    try:
        if inlabs._minutos_desde(history.get("cura_em")) < 60:
            return
    except (TypeError, ValueError):  # formato antigo (só a data)
        pass
    history["cura_em"] = inlabs.agora().isoformat(timespec="seconds")  # antes de baixar: falhou, espera 1h
    s = inlabs.login()
    for d in dias:
        atos = atos_inlabs(d, s)
        if atos:  # dia sem edição (feriado) não fica marcado: a lista é barata
            inlabs._grava_json(f"cura-{d.isoformat()}.json", {"atos": atos})


RETRO_CHAVE = "retro_biometano"
RETRO_DIAS_POR_CICLO = 5  # ~4 edições (~20 s): cabe folgado no timeout de 200 s do ciclo


def _retro_biometano(history, hoje):
    """Uma vez só (14/12/2026): os atos de biometano (ANP/CONFAZ/CNPE) dos dias que
    o histórico já tinha antes da regra nova. Varre de hoje para trás até o corte de
    retenção, RETRO_DIAS_POR_CICLO dias por ciclo, e só acrescenta esses atos: os do
    MME/ANEEL já estão lá. Não manda nada para o Telegram (só daqui para a frente).
    history[RETRO_CHAVE] = próximo dia a varrer, ou "fim"."""
    prox = history.get(RETRO_CHAVE) or hoje.isoformat()
    if prox == "fim":
        return []
    corte = hoje - timedelta(days=HISTORY_RETENTION_DAYS)
    d, s, achados = date.fromisoformat(prox), inlabs.login(), []
    for _ in range(RETRO_DIAS_POR_CICLO):
        if d < corte:
            break
        try:
            achados += [a for a in atos_inlabs(d, s) if not e_mme(a)]
        except Exception as e:  # tenta o mesmo dia no próximo ciclo
            print(f"::warning::DOU biometano (dias anteriores) {d}: {type(e).__name__} {str(e)[:120]}")
            break
        d -= timedelta(days=1)
    history[RETRO_CHAVE] = "fim" if d < corte else d.isoformat()
    print(f"[dou] biometano, dias anteriores: {len(achados)} atos; próximo = {history[RETRO_CHAVE]}")
    return achados


def loop():
    """Ciclo do alerts-loop, depois do dou_telegram: lê as edições que ele baixou
    (.dou_cache), atualiza o histórico da aba DOU e manda o e-mail (1x por dia)."""
    import dou_telegram

    if not inlabs.configurado():
        print("[dou] sem INLABS neste ambiente, nada a fazer")
        return
    agora = inlabs.agora()
    hoje = agora.date()
    if not dou_telegram.HORA_INICIO <= agora.hour < dou_telegram.HORA_FIM:
        return
    history = _carrega_history()
    antes = json.dumps({k: v for k, v in history.items() if k != "last_updated"}, sort_keys=True)

    edicoes = {}
    for z in sorted(inlabs.CACHE_DIR.glob("????-??-??-DO1*.zip")):
        edicoes[z.stem] = inlabs.parse_zip(z.read_bytes())
    atos = [a for lista in edicoes.values() for a in lista]
    cobertos = {k[:10] for k in edicoes if k.endswith("DO1")} | {f.stem[5:] for f in inlabs.CACHE_DIR.glob(CURA_GLOB)}
    try:
        _cura(history, hoje, cobertos)
    except Exception as e:
        print(f"::warning::DOU histórico: recuperação de dia sem ato falhou ({type(e).__name__}: {str(e)[:120]})")
    curados = [a for f in sorted(inlabs.CACHE_DIR.glob(CURA_GLOB)) for a in inlabs._le_json(f.name).get("atos") or []]
    atos += curados

    try:
        retro = _retro_biometano(history, hoje)
    except Exception as e:
        retro = []
        print(f"::warning::DOU biometano (dias anteriores): {type(e).__name__} {str(e)[:120]}")

    added, pruned = mescla(history, [hit_do_ato(a) for a in atos + retro])
    # Ato ainda na fila do Telegram espera: o resumo dele sai no mesmo ciclo em que for enviado.
    enviados = set(dou_telegram.load_state()["enviados"]) | {a["id"] for a in curados}
    feitos = resumir_atos(history, atos, limite=dou_telegram.CAP_POR_CICLO,
                          prontos=inlabs._le_json("resumos.json"), so=enviados)
    # Os de dias anteriores não passam pelo Telegram: resumo aqui (são poucos por ciclo).
    feitos += resumir_atos(history, retro, limite=len(retro))

    # E-mail: 1x por dia, quando a edição normal de hoje foi lida e tem ato. Só MME/ANEEL
    # (o biometano vai para a aba e o Telegram, escolha dele).
    do1 = edicoes.get(f"{hoje.isoformat()}-DO1")
    if do1 and history.get("email_enviado") != hoje.isoformat() \
            and inlabs._minutos_desde(history.get("email_tentativa")) >= 60:
        history["email_tentativa"] = agora.isoformat(timespec="seconds")
        try:
            hits = [hit_do_ato(a) for k, l in edicoes.items() if k.startswith(hoje.isoformat())
                    for a in l if e_mme(a)]
            pretty = hoje.strftime("%d/%m/%Y")
            send_email(f"DOU MME/ANEEL — {pretty}", render_html(group_by_taxonomy(hits), pretty))
            history["email_enviado"] = hoje.isoformat()
            print(f"[dou] e-mail enviado: {len(hits)} atos")
        except Exception as e:  # tenta de novo em 1h; sem o texto do erro (pode citar o destinatário)
            print(f"::warning::DOU e-mail: falhou ({type(e).__name__}), nova tentativa em 1h")

    mudou = json.dumps({k: v for k, v in history.items() if k != "last_updated"}, sort_keys=True) != antes
    # Sem novidade, só renova o "atualizado em" da aba 1x por hora.
    if mudou or inlabs._minutos_desde(history.get("last_updated")) >= 60:
        _save_history(history)
    print(f"[dou] +{added} atos, -{pruned} antigos, {feitos} resumos" + ("" if mudou else " (sem novidade)"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--date",
        default=datetime.now().strftime("%d-%m-%Y"),
        help="Data de publicação no formato dd-mm-aaaa (padrão: hoje)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Imprime no stdout em vez de enviar email",
    )
    parser.add_argument(
        "--backfill",
        type=int,
        default=0,
        help="Popula dou_history.json com últimos N dias (sem enviar email)",
    )
    parser.add_argument(
        "--summarize-only",
        action="store_true",
        help="Apenas resume items pendentes em dou_history.json (sem scrape, sem email)",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Faz scrape + summarize mas NÃO envia email (útil pra multi-cron resilience)",
    )
    parser.add_argument(
        "--email-if-new",
        action="store_true",
        help="Envia email APENAS se houver items novos adicionados nesta run (multi-cron friendly)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Ciclo do alerts-loop: histórico + e-mail a partir das edições já baixadas",
    )
    args = parser.parse_args()

    if args.loop:
        loop()
        return

    # Só o Actions tem a conta do INLABS. Sem ela, nem tenta o in.gov.br (recusa robô)
    # nem reescreve o dou_history.json (o PC conflitaria com o loop e perderia atos).
    if not inlabs.configurado():
        print("[dou] sem INLABS neste ambiente: a coleta do DOU é do alerts-loop, no Actions", file=sys.stderr)
        return

    if args.summarize_only:
        summarize_pending_history()
        return

    if args.backfill > 0:
        for i in range(args.backfill):
            dia = inlabs.agora().date() - timedelta(days=i)
            try:
                print(f"\n=== Backfill {dia} ({i + 1}/{args.backfill}) ===", file=sys.stderr)
                atos = atos_inlabs(dia)
                history = _carrega_history()
                added, _ = mescla(history, [hit_do_ato(a) for a in atos])
                feitos = resumir_atos(history, atos, limite=MAX_SUMMARIZE_PER_RUN)
                _save_history(history)
                print(f"::notice::backfill {dia}: {len(atos)} atos no DOU, +{added} no histórico, {feitos} resumos")
            except Exception as e:
                print(f"::warning::backfill {dia}: {type(e).__name__} {str(e)[:150]}")
        return

    print(f"Buscando DOU {args.date} (seção 1)…", file=sys.stderr)
    atos = atos_inlabs(datetime.strptime(args.date, "%d-%m-%Y").date())
    # E-mail (e o --email-if-new) só MME/ANEEL; os de biometano entram só no histórico.
    hits = [hit_do_ato(a) for a in atos if e_mme(a)]
    history = _carrega_history()
    added, _ = mescla(history, hits)
    mescla(history, [hit_do_ato(a) for a in atos if not e_mme(a)])
    if not args.dry_run:
        resumir_atos(history, atos, limite=MAX_SUMMARIZE_PER_RUN)
        _save_history(history)
    tree = group_by_taxonomy(hits)
    print(f"  {len(hits)} atos do MME/ANEEL ({added} novos no histórico)", file=sys.stderr)

    pretty_date = args.date.replace("-", "/")
    subject = f"DOU MME/ANEEL — {pretty_date}"

    if args.dry_run:
        sys.stdout.reconfigure(encoding="utf-8")
        print(render_text(tree, pretty_date))
        return

    # Skip email se --no-email OR (--email-if-new e added==0)
    # Multi-cron resilience: 5 crons firando 10:17, 11:17, 12:17, 13:17, 14:17 UTC.
    # Primeiro a pegar items novos manda email; rodadas seguintes não duplicam.
    if args.no_email:
        print("[email] --no-email — skip", file=sys.stderr)
        return
    if args.email_if_new and added == 0:
        print(f"[email] --email-if-new e 0 items novos — skip", file=sys.stderr)
        return

    html = render_html(tree, pretty_date)
    result = send_email(subject, html)
    print(f"sent: id={result.get('id', '?')}", file=sys.stderr)


if __name__ == "__main__":
    main()
