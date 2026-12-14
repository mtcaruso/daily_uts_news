"""Consultas públicas da ANP (www.gov.br/anp), para acompanhar as de biometano
(pedido de 14/12/2026, depois do biometano no DOU).

A ANP não tem API: são três listagens HTML por ano (Plone clássico), cada uma com
o título ("Consulta e Audiência Públicas nº 31/2026"), o objetivo e os prazos em
texto corrido, e uma página própria por consulta com os documentos (aviso, nota
técnica, minuta, contribuições, relatório, resolução final):

    consulta-audiencia-publica/{ano}       Objetivo: … Consulta Pública: 07/12/2026 a 21/12/2026 Audiência Pública: 12/01/2027
    consulta-previa/{ano}                  … de 28/10/2026 06h00 até 11/12/2026 22h00
    tomada-publica-de-contribuicoes/{ano}  Tomada de Subsídios nº 1/2026 - … Período da Tomada de Subsídios: 30/9 a 2/11/2026

Datas sem zero à esquerda e sem ano no início acontecem ("4/12/2026 a 18/1/2027",
"30/9 a 2/11/2026"). Usado por alerts.alert_anp_cp (Telegram) e regulatorio.py
(Monitor e aba Consultas do clipping, via alerts_state["anp_cp"]).
"""
import hashlib
import html
import re
import unicodedata

import requests

BASE = "https://www.gov.br/anp/pt-br/assuntos/consultas-e-audiencias-publicas/"
LISTAS = ("consulta-audiencia-publica", "consulta-previa", "tomada-publica-de-contribuicoes")
UA = {"User-Agent": "Mozilla/5.0 (compatible; monitor-regulatorio)"}

_CAB = re.compile(
    r"(Consulta\s+e\s+Audi[êe]ncias?\s+P[úu]blicas?|Consulta\s+P[úu]blica|Audi[êe]ncia\s+P[úu]blica|"
    r"Consulta\s+Pr[ée]via|Tomada\s+de\s+Subs[íi]dios|Tomada\s+P[úu]blica\s+de\s+Contribui[çc][õo]es)"
    r"\s+n[º°o.]*\s*(\d{1,3})\s*/\s*(\d{4})", re.IGNORECASE)
# Data com ou sem ano ("25/07 a 01/08 (5 dias)"), sem pegar pedaço de "nº 969/2024"
_DATA = r"(?<![\d/])\d{1,2}/\d{1,2}(?:/\d{4})?(?![\d/])"
_PERIODO = re.compile(rf"({_DATA})\s*(?:\d{{1,2}}h\d{{0,2}}\s*)?(?:a|at[ée])\s*({_DATA})", re.IGNORECASE)
_AUDIENCIA = re.compile(rf"Audi[êe]ncia\s+p[úu]blica\s*:?\s*({_DATA})", re.IGNORECASE)
_CORTE_OBJ = re.compile(r"\s(?:Consulta\s+p[úu]blica\s*:|(?:Data\s+da\s+)?Audi[êe]ncia\s+p[úu]blica\s*:|"
                        r"Per[íi]odo\b|de\s+\d{1,2}/\d{1,2}/\d{4}|publicado\s+\d)", re.IGNORECASE)
# Botões de compartilhar, e-mail e âncoras; "share" solto pegaria SharePoint
_NAO_DOC = re.compile(r"facebook\.com/sharer|twitter\.com/intent|x\.com/intent|linkedin\.com/(?:share|shareArticle)|"
                      r"whatsapp|mailto:|^#|javascript:", re.IGNORECASE)


class FonteFora(Exception):
    """Página da ANP fora do ar ou sem o conteúdo esperado."""


def sem_acento(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def cita_biometano(texto: str) -> bool:
    return "biometano" in sem_acento(texto)


def _texto(h: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", h)).split())


def _iso(d: str, ano_ref: str = None) -> str | None:
    """'4/12/2026' → '2026-12-04'; '30/9' + ano_ref → '2026-09-30'."""
    p = d.split("/")
    if len(p) == 2 and ano_ref:
        p.append(ano_ref)
    if len(p) != 3:
        return None
    try:
        dia, mes, ano = int(p[0]), int(p[1]), int(p[2])
        return f"{ano:04d}-{mes:02d}-{dia:02d}" if 1 <= mes <= 12 and 1 <= dia <= 31 else None
    except ValueError:
        return None


def _sigla(tipo: str) -> str:
    t = sem_acento(tipo)
    if t.startswith("consulta previa"):
        return "CPrévia"
    if t.startswith("tomada"):
        return "TS"
    if t.startswith("audiencia"):
        return "AP"
    return "CP"


def _corpo(pagina: str) -> str:
    """HTML do conteúdo da página (sem menu, rodapé nem botões de compartilhar)."""
    i = pagina.find('id="content-core"')
    if i < 0:
        raise FonteFora("página da ANP sem content-core (layout mudou?)")
    j = pagina.find("Compartilhe", i)
    return re.sub(r"<script.*?</script>|<style.*?</style>", "", pagina[i:j if j > 0 else None], flags=re.DOTALL)


def _get(url: str, s=None) -> str:
    try:
        r = (s or requests).get(url, headers=UA, timeout=40)
    except requests.RequestException as e:
        raise FonteFora(f"ANP {url.rsplit('/', 2)[-2:]}: {type(e).__name__}") from e
    if r.status_code != 200 or "require_login" in r.url:
        raise FonteFora(f"ANP {url.rsplit('/', 2)[-2:]}: HTTP {r.status_code}")
    return r.text


def listar(lista: str, ano: int, s=None, opcional: bool = False) -> list:
    """Itens de uma listagem: [{id, tipo, sigla, numero, ano, objetivo, inicio, fim,
    audiencia, link, texto}]. Página que não existe devolve [] para consulta prévia
    e tomada de subsídios (não têm página todo ano) e, com opcional=True, também
    para a listagem principal (ano corrente: em janeiro a página dá 404 até a 1ª
    consulta do ano, visto em 14/12/2026 com /2027)."""
    try:
        pagina = _get(f"{BASE}{lista}/{ano}", s)
    except FonteFora:
        if opcional or lista != LISTAS[0]:
            return []
        raise
    corpo = _corpo(pagina)
    links = {}
    for u, t in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', corpo, re.DOTALL):
        m = _CAB.search(_texto(t))
        if m:
            links.setdefault((int(m[2]), m[3]), html.unescape(u))
    txt = _texto(corpo.split(">", 1)[1] if ">" in corpo else corpo)
    # Corta em cada título; a mesma consulta citada de novo dentro do texto não abre bloco.
    cabs, vistos = [], set()
    for m in _CAB.finditer(txt):
        if (int(m[2]), m[3]) not in vistos:
            vistos.add((int(m[2]), m[3]))
            cabs.append(m)
    out = []
    for k, m in enumerate(cabs):
        resto = txt[m.end(): cabs[k + 1].start() if k + 1 < len(cabs) else len(txt)].strip(" -–:")
        num, ano_cp = int(m[2]), m[3]
        tipo = " ".join(m[1].split())
        aud = _AUDIENCIA.search(resto)
        audiencia = _iso(aud[1], ano_cp) if aud else None
        per = _PERIODO.search(resto)
        fim = _iso(per[2], (audiencia or ano_cp)[:4]) if per else None
        inicio = _iso(per[1], fim[:4] if fim else ano_cp) if per else None
        if inicio and fim and inicio > fim:  # "30/12 a 15/1/2027": o início é do ano anterior
            inicio = _iso(per[1], str(int(fim[:4]) - 1))
        corte = _CORTE_OBJ.search(" " + resto)
        objetivo = (" " + resto)[:corte.start()].strip() if corte else resto
        objetivo = re.sub(r"^Objetivos?\s*:\s*", "", objetivo, flags=re.IGNORECASE).strip(" -–:")
        slug = {"consulta-previa": "cpv", "tomada-publica-de-contribuicoes": "ts"}.get(lista, "cp")
        out.append({
            "id": f"anp-{slug}-{num}-{ano_cp}", "tipo": tipo, "sigla": _sigla(tipo),
            "numero": f"{num}/{ano_cp}", "ano": ano_cp, "objetivo": objetivo[:1500],
            "inicio": inicio, "fim": fim, "audiencia": audiencia,
            "link": links.get((num, ano_cp)) or f"{BASE}{lista}/{ano}", "texto": resto[:4000],
        })
    return out


def detalhe(item: dict, s=None) -> dict | None:
    """Página da consulta: {"texto", "docs": [{k, t, u}]}. None se o link não é a
    página desta consulta (a listagem às vezes aponta para outra coisa)."""
    if not item["link"] or item["link"].rstrip("/").endswith(f"/{item['ano']}"):
        return None
    pagina = _get(item["link"], s)
    h1 = _texto((re.search(r"<h1[^>]*>(.*?)</h1>", pagina, re.DOTALL) or [None, ""])[1])
    num, ano = item["numero"].split("/")
    if not re.search(rf"n[º°o.]*\s*0*{num}\s*/\s*{ano}", h1, re.IGNORECASE):
        return None
    corpo = _corpo(pagina)
    docs, vistos = [], set()
    for u, t in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', corpo, re.DOTALL):
        t, u = _texto(t), html.unescape(u)
        if not t or _NAO_DOC.search(u) or u in vistos:
            continue
        vistos.add(u)
        docs.append({"k": hashlib.sha1(u.encode()).hexdigest()[:10], "t": t[:200], "u": u})
    return {"texto": _texto(corpo)[:20000], "docs": docs}
