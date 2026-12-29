"""Consultas e audiências públicas da ARSESP (site novo, desde 22/12/2026).

Em 22/12/2026 a ARSESP trocou o SharePoint (que tinha uma API) pelo portal do
Governo de SP: uma página por ano, editada à mão, com o cabeçalho de cada consulta
(área, datas, assunto, situação) seguido da tabela "Documentos Relacionados". Os
endereços antigos (/SitePages, /_api) caem na página inicial com HTTP 200.

- A tabela mostra 10 documentos por página; o resto (em geral as contribuições, que
  entram no fim) só vem pelos links da paginação: `completa_docs`.
- Cada arquivo tem um código fixo (.../items/{código}/...): é a chave do documento;
  a data em que ele foi publicado sai da ficha desse código: `criado_em`.
- Ano que ainda não existe (janeiro) devolve uma página sem nenhuma consulta.
"""
import html
import re
from datetime import datetime, timedelta
from urllib.parse import urljoin

import requests

SITE = "https://www.arsesp.sp.gov.br"
BASE = SITE + "/arsesp/transparencia/participacao_social/"
LISTAS = {"CP": "consulta_publica", "AP": "audiencia_publica"}
MAX_PAGINAS = 12  # teto de páginas da tabela de uma consulta
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

_LIXO = re.compile(r"<!--.*?-->|<script\b.*?</script>|<style\b.*?</style>", re.DOTALL | re.IGNORECASE)
_LINHA = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_ARQUIVO = re.compile(r"""href=['"](/dx/api/dam/[^'"]*?/items/([0-9a-f-]{30,40})[^'"]*)""", re.IGNORECASE)
_PAGINA = re.compile(r"""<a\s[^>]*?href=['"]([^'"]+)['"][^>]*?title=['"]Link para a p[^'"\d]{3,12}(\d+)['"][^>]*>""",
                     re.IGNORECASE)
_ANCORA = re.compile(r"""<span id=['"](Z7_\w+)['"]></span>""")
_BLOCO = re.compile(r"</(?:p|div|h\d|li|td|tr|section|blockquote|button)>|<br\s*/?>", re.IGNORECASE)
_TITULO = re.compile(r"^(Consulta|Audi[êe]ncia) P[úu]blica\b\D{0,12}(\d+)\s*/\s*(\d{4})\W*$", re.IGNORECASE)
_NOMES = r"[ÁA]rea|Setor|Data(?:\s+(?:de\s+)?(?:in[íi]cio|fim|abertura|encerramento))?|Hor[áa]rio|Assunto|Situa[çc][ãa]o|Local"
_CAMPO = re.compile(rf"^({_NOMES})\s*:\s*(.*)$", re.IGNORECASE)
_DOC, _PAG, _ANC, _SEP = "\x01", "\x02", "\x03", "\x04"  # marcas no texto


class Fora(Exception):
    """Site fora do ar, bloqueado ou com o layout mudado."""


def _texto(h: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", h)).split())


def _linhas(pagina: str) -> list:
    """HTML → linhas de texto; documento, link de página e âncora viram marcas."""
    def doc(m):
        a = _ARQUIVO.search(m.group(1))
        if not a:
            return m.group(0)
        titulo = _texto(m.group(1)[:m.group(1).rfind("<td")])
        return f"\n{_DOC}{a.group(2)}{_SEP}{a.group(1)}{_SEP}{html.escape(titulo)}\n"

    h = _LINHA.sub(doc, _LIXO.sub("", pagina))
    h = _PAGINA.sub(lambda m: f"\n{_PAG}{m.group(2)}{_SEP}{m.group(1)}\n", h)
    h = _ANCORA.sub(lambda m: f"\n{_ANC}{m.group(1)}\n", h)
    linhas = (" ".join(html.unescape(re.sub(r"<[^>]+>", "", l)).split()) for l in _BLOCO.sub("\n", h).split("\n"))
    return [l for l in linhas if l]


def _data(s: str):
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s or "")
    return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}" if m else None


def _campos(txt: list) -> dict:
    """["Área: Saneamento", "Assunto: …", "(continuação)"] → {"area": …}"""
    out, atual = {}, None
    for l in txt:
        m = _CAMPO.match(l)
        if m:
            n = m.group(1).lower()
            atual = ("area" if n[0] in "áa" and n.endswith("rea") or n == "setor" else
                     "fim" if "fim" in n or "encerr" in n else "inicio" if n.startswith("data") else
                     "hora" if n.startswith("hor") else n[:7].replace("ç", "c"))
            out[atual] = m.group(2).strip()
        elif atual:
            out[atual] = f"{out[atual]} {l}".strip()
    return out


def parse(pagina: str, sigla: str, url: str) -> list:
    """Consultas de uma página de ano, na ordem do site (mais nova primeiro)."""
    m = re.search(r"""<base\s[^>]*href=['"]([^'"]+)""", pagina, re.IGNORECASE)
    base = urljoin(url, html.unescape(m.group(1))) if m else url
    linhas = _linhas(pagina)
    itens, cur, ancora, aberto = {}, None, None, False
    for i, l in enumerate(linhas):
        m = _TITULO.match(l)
        # O nome de um documento também pode ser "Audiência Pública Nº 05/2026": título
        # de verdade é o que vem seguido dos campos.
        if m and any(_CAMPO.match(x) for x in linhas[i + 1:i + 4]):
            numero = f"{int(m.group(2)):02d}/{m.group(3)}"
            cur = {"id": f"arsesp-{sigla.lower()}-{numero.replace('/', '-')}", "sigla": sigla, "numero": numero,
                   "txt": [], "docs": [], "paginas": {}, "link": url + (f"#{ancora}" if ancora else "")}
            itens.setdefault(cur["id"], cur)
            aberto = True
        elif l[0] == _ANC or l.startswith("Z7_"):
            ancora, aberto = (l[1:] if l[0] == _ANC else ancora), False
        elif cur is None:
            continue
        elif l[0] == _DOC:
            k, u, t = l[1:].split(_SEP, 2)
            if k not in {d["k"] for d in cur["docs"]}:
                cur["docs"].append({"k": k, "t": t.strip() or "(documento)", "u": urljoin(SITE, u)})
            aberto = False
        elif l[0] == _PAG:
            n, _, u = l[1:].partition(_SEP)
            cur["paginas"][int(n)] = urljoin(base, u)
        elif aberto:
            cur["txt"].append(l)
    out = []
    for it in itens.values():
        c = _campos(it.pop("txt"))
        ini, fim = _data(c.get("inicio")), _data(c.get("fim"))
        hora = re.search(r"(\d{1,2})\s*[h:]\s*(\d{2})?", c.get("hora") or re.sub(r"[\d/]{8,10}", "", c.get("inicio", "")))
        out.append({**it, "area": c.get("area", ""), "assunto": c.get("assunto", ""), "situacao": c.get("situaca", ""),
                    "inicio": ini if sigla == "CP" else None, "fim": fim if sigla == "CP" else ini,
                    "hora": f"{int(hora.group(1)):02d}h{hora.group(2) or '00'}" if sigla == "AP" and hora else None})
    return out


def _baixa(url: str, s) -> str:
    try:
        r = s.get(url, timeout=40, headers=_UA)
        r.raise_for_status()
    except requests.RequestException as e:
        raise Fora(f"site da ARSESP: {e}") from e
    r.encoding = "utf-8"
    return r.text


def listar(sigla: str, ano: int, s=None) -> list:
    """Consultas (CP) ou audiências (AP) de um ano; lista vazia se não houver."""
    url = f"{BASE}{LISTAS[sigla]}/{ano}"
    pagina = _baixa(url, s or requests)
    if LISTAS[sigla] not in pagina:
        raise Fora(f"página de {LISTAS[sigla]} {ano} não é a esperada (layout mudou?)")
    return [i for i in parse(pagina, sigla, url) if i["numero"].endswith(str(ano))]


def completa_docs(it: dict, s=None) -> list:
    """Todos os documentos da consulta, seguindo as páginas da tabela dela."""
    docs, paginas, lidas = {d["k"]: d for d in it["docs"]}, dict(it["paginas"]), {1}
    while len(lidas) < MAX_PAGINAS and set(paginas) - lidas:
        n = min(set(paginas) - lidas)
        lidas.add(n)
        outro = next((x for x in parse(_baixa(paginas[n], s or requests), it["sigla"], it["link"].split("#")[0])
                      if x["id"] == it["id"]), None)
        if outro is None:
            raise Fora(f"{it['id']}: página {n} dos documentos sem a consulta")
        for d in outro["docs"]:
            docs.setdefault(d["k"], d)
        for k, u in outro["paginas"].items():
            paginas.setdefault(k, u)
    return list(docs.values())


def criado_em(doc: dict, s=None):
    """Dia e hora (Brasília, 'AAAA-MM-DDTHH:MM') em que o arquivo entrou no site, ou None."""
    try:
        r = (s or requests).get(doc["u"].split("/renditions/")[0], timeout=20, headers=_UA)
        r.raise_for_status()
        d = datetime.strptime(r.json()["created"][:19], "%Y-%m-%dT%H:%M:%S") - timedelta(hours=3)
        return d.strftime("%Y-%m-%dT%H:%M")
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None
