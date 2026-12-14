"""Cliente do INLABS (inlabs.in.gov.br), o serviço da Imprensa Nacional para download
automático do DOU em XML. Fonte do DOU desde 01/12/2026: o in.gov.br passou a
recusar robôs em ~26/11 ("Request Rejected") e NÃO deve ser contornado.

Usado por dou_telegram.py (mensagens), dou_mme.py (aba DOU e e-mail) e alerts.py
(CP/TS da ANEEL na Seção 3). Exige os secrets INLABS_EMAIL e INLABS_PASSWORD, que só
existem no Actions. Login e download seguem o script oficial
(github.com/Imprensa-Nacional/inlabs). Arquivo de ~4 meses; DO1 tem ~18 MB, por isso
tudo passa pelo .dou_cache/ (fora do git, dura o elo do alerts-loop).
"""
import io
import json
import os
import re
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from xml.etree import ElementTree

import requests

URL_LOGIN = "https://inlabs.in.gov.br/logar.php"
URL_DOWNLOAD = "https://inlabs.in.gov.br/index.php"
CACHE_DIR = Path(".dou_cache")
BRT = timezone(timedelta(hours=-3))
ESPERA_LOGIN_MIN = 30   # login recusado: não insistir, para não travar a conta
POLL_MIN = 15           # edição do dia ainda não publicada
POLL_EXTRA_MIN = 60     # edição extra, e qualquer uma no fim de semana


class FonteFora(Exception):
    """INLABS sem login, fora do ar ou devolvendo algo que não é o .zip."""


def configurado() -> bool:
    return bool(os.environ.get("INLABS_EMAIL") and os.environ.get("INLABS_PASSWORD"))


def agora() -> datetime:
    return datetime.now(BRT)


def _le_json(nome: str) -> dict:
    try:
        return json.loads((CACHE_DIR / nome).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _grava_json(nome: str, dados) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    (CACHE_DIR / nome).write_text(json.dumps(dados, ensure_ascii=False), encoding="utf-8")


def _minutos_desde(iso) -> float:
    return (agora() - datetime.fromisoformat(iso)).total_seconds() / 60 if iso else float("inf")


def login() -> requests.Session:
    if not configurado():
        raise FonteFora("sem INLABS_EMAIL/INLABS_PASSWORD neste ambiente")
    if _minutos_desde(_le_json("login_recusado.json").get("em")) < ESPERA_LOGIN_MIN:
        raise FonteFora("login no INLABS recusado há menos de 30min, aguardando")
    s = requests.Session()
    r = s.post(URL_LOGIN, timeout=40,
               data={"email": os.environ["INLABS_EMAIL"].strip(), "password": os.environ["INLABS_PASSWORD"]},
               headers={"Content-Type": "application/x-www-form-urlencoded"})
    if not s.cookies.get("inlabs_session_cookie"):
        _grava_json("login_recusado.json", {"em": agora().isoformat()})
        raise FonteFora(f"login no INLABS recusado (HTTP {r.status_code}): conferir INLABS_EMAIL/INLABS_PASSWORD")
    s.headers["origem"] = "736372697074"  # do script oficial
    return s


def _sem_sessao(r) -> bool:
    return "acessar.php" in r.url or bool(re.search(r"type=[\"']?password", r.text[:20000], re.IGNORECASE))


def listar(s: requests.Session, dia: str) -> set:
    """Seções com .zip publicado no dia ({'DO1', 'DO1E', 'DO3', …}). Medido em
    01/12/2026: o INLABS NÃO dá 404. Dia sem edição (fim de semana, feriado, ou
    hoje antes de sair) redireciona para a raiz (?p=); arquivo que não existe
    devolve a página "Request Rejected" do firewall deles, então nunca pedir um
    arquivo fora da lista; sessão caída redireciona para o login (acessar.php)."""
    cache = s.__dict__.setdefault("_listas_inlabs", {})
    if dia in cache:
        return cache[dia]
    r = s.get(URL_DOWNLOAD, params={"p": dia}, timeout=60)
    if r.status_code != 200 or _sem_sessao(r):
        raise FonteFora(f"INLABS: listagem de {dia} sem sessão (HTTP {r.status_code}, foi para o login)")
    if not r.url.rstrip("/").endswith(f"p={dia}"):
        cache[dia] = set()  # voltou para a raiz: não há edição nesse dia (ainda)
    else:
        cache[dia] = set(re.findall(rf"dl={re.escape(dia)}-(DO\dE?)\.zip", unescape(r.text)))
    return cache[dia]


def baixar(s: requests.Session, dia: str, secao: str) -> bytes | None:
    """bytes do .zip, ou None se a edição não existe (ainda não saiu / sem extra)."""
    if secao not in listar(s, dia):
        return None
    r = s.get(URL_DOWNLOAD, params={"p": dia, "dl": f"{dia}-{secao}.zip"}, timeout=180)
    if r.status_code != 200 or not r.content.startswith(b"PK"):
        raise FonteFora(f"INLABS {dia} {secao}: HTTP {r.status_code}, listado mas a resposta não é .zip")
    return r.content


def texto(html: str) -> str:
    t = re.sub(r"</(?:p|tr|div|h\d|li)>|<br\s*/?>", "\n", html or "", flags=re.IGNORECASE)
    t = unescape(re.sub(r"<[^>]+>", " ", t))
    linhas = (" ".join(l.split()) for l in t.splitlines())
    return "\n".join(l for l in linhas if l)


def _sem_acento(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


# Biometano (pedido de 14/12/2026, para mapear o mercado): destes órgãos entra
# QUALQUER ato que cite "biometano" (título, ementa, texto ou anexo). O MME e a
# ANEEL continuam entrando inteiros. Escolhas dele: aba DOU + Telegram, sem e-mail.
ORGAOS_BIOMETANO = {
    "agencia nacional do petroleo": "ANP",
    "conselho nacional de politica fazendaria": "CONFAZ",
    "conselho nacional de politica energetica": "CNPE",
}


def _orgao_biometano(orgao: str) -> str:
    o = _sem_acento(orgao)
    return next((sigla for chave, sigla in ORGAOS_BIOMETANO.items() if chave in o), "")


def cita_biometano(ato: dict) -> bool:
    return "biometano" in _sem_acento(" ".join((ato["titulo"], ato["ementa"], ato["texto"])))


def fonte(ato: dict) -> str:
    if "Agência Nacional de Energia Elétrica" in ato["orgao"]:
        return "ANEEL"
    return _orgao_biometano(ato["orgao"]) or "MME"


def parse_zip(conteudo: bytes) -> list:
    """Atos do MME/ANEEL do .zip (mesmo filtro de órgão do dou_mme), mais os da
    ANP/CONFAZ/CNPE que citam biometano (ato["biometano"] marca todo ato que cita,
    de qualquer órgão). Anexo e tabela vêm em arquivos separados, com o mesmo
    idMateria: entram no texto do ato."""
    import dou_mme  # tardio: dou_mme também importa este módulo

    atos = {}
    with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
        for nome in sorted(n for n in z.namelist() if n.lower().endswith(".xml")):
            try:
                art = ElementTree.fromstring(z.read(nome)).find(".//article")
            except ElementTree.ParseError as e:
                print(f"::warning::DOU: {nome} com XML inválido ({e})")
                continue
            if art is None:
                continue
            orgao = art.get("artCategory") or ""
            mme = dou_mme.is_mme({"hierarchyStr": orgao, "hierarchyList": orgao.split("/")})
            if not mme and not _orgao_biometano(orgao):
                continue
            campo = lambda c: texto(art.findtext(f"body/{c}") or "")
            uid = art.get("idMateria") or art.get("id")
            ato = atos.setdefault(uid, {"id": uid, "titulo": "", "tipo": "", "ementa": "", "textos": [],
                                        "orgao": orgao, "data": art.get("pubDate") or "", "link": "",
                                        "so_biometano": not mme})
            titulo = " ".join(campo("Identifica").split())
            if titulo and not ato["titulo"]:
                ato.update(titulo=titulo, tipo=art.get("artType") or "", ementa=campo("Ementa"),
                           link=(art.get("pdfPage") or "").strip())
            ato["textos"].append(campo("Texto"))
    out = []
    for ato in atos.values():
        ato["texto"] = "\n".join(t for t in ato.pop("textos") if t)
        ato["titulo"] = ato["titulo"] or ato["tipo"] or "Ato sem título"
        cita = cita_biometano(ato)
        if ato.pop("so_biometano") and not cita:
            continue
        if cita:
            ato["biometano"] = True
        out.append(ato)
    # MME primeiro, depois ANEEL, depois os de biometano; dentro de cada um, na ordem do número
    ordem = {"MME": 0, "CNPE": 0, "ANEEL": 1}
    return sorted(out, key=lambda a: (ordem.get(fonte(a), 2), a["titulo"].lower(), a["id"]))


def edicao(dia: str, secao: str, sessao: list) -> list | None:
    """Atos da edição (dia 'aaaa-mm-dd'), baixando no máximo a cada POLL_MIN/
    POLL_EXTRA_MIN. [] = não existe (404); None = ainda não é hora de olhar de novo.
    Guarda só os atos já filtrados (o zip da Seção 3 é grande). sessao = lista
    preguiçosa: um login por execução, e só se houver download."""
    nome, polls = f"{dia}-{secao}.atos.json", _le_json("polls.json")
    ja_lida = (CACHE_DIR / nome).exists()
    espera = POLL_EXTRA_MIN if ja_lida or secao.endswith("E") or agora().weekday() >= 5 else POLL_MIN
    if _minutos_desde(polls.get(nome)) < espera:
        return _le_json(nome).get("atos")
    if not sessao:
        sessao.append(login())
    conteudo = baixar(sessao[0], dia, secao)
    atos = parse_zip(conteudo) if conteudo is not None else []
    if conteudo is not None:
        _grava_json(nome, {"atos": atos})
    polls[nome] = agora().isoformat()
    _grava_json("polls.json", polls)
    return atos
