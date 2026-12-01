"""DOU (Seção 1) → Telegram: uma mensagem por ato do MME e da ANEEL, com o número
do ato em negrito e o resumo embaixo (a pedido, 01/12/2026):

    Despacho nº 4.440, de 24 de novembro de 2026:
    Libera para operação em teste as unidades UG01 e UG02 da UFV Fortlev Sede I…

Só para o Telegram do dono: não vai pra ntfy, WhatsApp, grupo nem canal do time
(notify.send_telegram_privado).

FONTE: INLABS (inlabs.in.gov.br), o serviço da Imprensa Nacional para download
automático do DOU em XML. Desde 26/11/2026 o in.gov.br responde "Request Rejected"
(firewall antirrobô) ao PC e ao Actions: NÃO contornar, o INLABS é o canal
permitido. Exige conta gratuita: secrets INLABS_EMAIL e INLABS_PASSWORD. Login e
download seguem o script oficial (github.com/Imprensa-Nacional/inlabs). Sem os
secrets, este script não faz nada.

Roda no alerts-loop.yml a cada ciclo (5min). A edição normal (DO1) é baixada uma
vez por dia; a extra (DO1E), no máximo 1x/hora. O .zip fica em .dou_cache/ (fora do
git) para os ciclos seguintes. Cada ciclo manda até CAP_POR_CICLO atos: o resumo
leva ~4,5s cada e um dia de 40 atos seguraria os alertas de CP/TS por 3min.

Estado: dou_telegram_state.json (só este script escreve).

Uso: python dou_telegram.py             # ciclo normal
     python dou_telegram.py --zip X.zip  # imprime as mensagens de um zip, não envia
"""
import io
import json
import os
import re
import sys
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from xml.etree import ElementTree

import requests

import dou_mme
import gemini_util
import notify

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

STATE_FILE = Path("dou_telegram_state.json")
CACHE_DIR = Path(".dou_cache")
BRT = timezone(timedelta(hours=-3))

URL_LOGIN = "https://inlabs.in.gov.br/logar.php"
URL_DOWNLOAD = "https://inlabs.in.gov.br/index.php"
SECOES = ("DO1", "DO1E")

HORA_INICIO, HORA_FIM = 7, 23  # BRT: sem mensagem de madrugada (saem às 7h)
CAP_POR_CICLO = 12
DIAS_ATRAS = 3            # loop parado no fim de semana/feriado: recupera até 3 dias
INTERVALO_EXTRA_MIN = 60  # edição extra: tenta de novo a cada 1h
INTERVALO_DO1_MIN = 15    # DO1 ainda não publicada: tenta a cada 15min
ESPERA_ERRO_MIN = 30      # login/download com erro: não insistir (não travar a conta)
AVISO_FALHA_HORAS = 3
RETENCAO_DIAS = 30


class FonteFora(Exception):
    """INLABS sem login, fora do ar ou devolvendo algo que não é o .zip."""


# ============== STATE ==============

def load_state() -> dict:
    st = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    for k in ("enviados", "edicoes"):
        st.setdefault(k, {})
    return st


def save_state(st: dict) -> None:
    corte = (agora().date() - timedelta(days=RETENCAO_DIAS)).isoformat()
    for k in ("enviados", "edicoes"):
        st[k] = {i: v for i, v in st[k].items() if (v if k == "enviados" else i[:10]) >= corte}
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def agora() -> datetime:
    return datetime.now(BRT)


def _minutos_desde(iso) -> float:
    if not iso:
        return float("inf")
    return (agora() - datetime.fromisoformat(iso)).total_seconds() / 60


# ============== INLABS ==============

def _login() -> requests.Session:
    s = requests.Session()
    r = s.post(URL_LOGIN, timeout=40,
               data={"email": os.environ["INLABS_EMAIL"].strip(), "password": os.environ["INLABS_PASSWORD"]},
               headers={"Content-Type": "application/x-www-form-urlencoded"})
    if not s.cookies.get("inlabs_session_cookie"):
        raise FonteFora(f"login no INLABS recusado (HTTP {r.status_code}): conferir INLABS_EMAIL/INLABS_PASSWORD")
    s.headers["origem"] = "736372697074"  # do script oficial
    return s


def _baixar(s: requests.Session, dia: str, secao: str) -> bytes | None:
    """bytes do .zip, ou None se a edição não existe (404: ainda não saiu/sem extra)."""
    r = s.get(URL_DOWNLOAD, params={"p": dia, "dl": f"{dia}-{secao}.zip"}, timeout=120)
    if r.status_code == 404:
        return None
    if r.status_code != 200 or not r.content.startswith(b"PK"):
        raise FonteFora(f"INLABS {dia} {secao}: HTTP {r.status_code}, resposta não é .zip")
    return r.content


# ============== PARSE ==============

def _texto(html: str) -> str:
    t = re.sub(r"</(?:p|tr|div|h\d|li)>|<br\s*/?>", "\n", html or "", flags=re.IGNORECASE)
    t = unescape(re.sub(r"<[^>]+>", " ", t))
    linhas = (" ".join(l.split()) for l in t.splitlines())
    return "\n".join(l for l in linhas if l)


def parse_zip(conteudo: bytes) -> list:
    """Atos do MME/ANEEL do .zip (mesmo filtro de órgão do dou_mme). Anexo e tabela
    vêm em arquivos separados, com o mesmo idMateria: entram no texto do ato."""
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
            if not dou_mme.is_mme({"hierarchyStr": orgao, "hierarchyList": orgao.split("/")}):
                continue
            campo = lambda c: _texto(art.findtext(f"body/{c}") or "")
            uid = art.get("idMateria") or art.get("id")
            ato = atos.setdefault(uid, {"id": uid, "titulo": "", "tipo": "", "ementa": "", "textos": [],
                                        "orgao": orgao, "data": art.get("pubDate") or "", "link": ""})
            titulo = " ".join(campo("Identifica").split())
            if titulo and not ato["titulo"]:
                ato.update(titulo=titulo, tipo=art.get("artType") or "", ementa=campo("Ementa"),
                           link=(art.get("pdfPage") or "").strip())
            ato["textos"].append(campo("Texto"))
    out = []
    for ato in atos.values():
        ato["texto"] = "\n".join(t for t in ato.pop("textos") if t)
        ato["titulo"] = ato["titulo"] or ato["tipo"] or "Ato sem título"
        out.append(ato)
    # MME primeiro, depois ANEEL; dentro de cada um, na ordem do número
    return sorted(out, key=lambda a: (fonte(a) == "ANEEL", a["titulo"].lower(), a["id"]))


def fonte(ato: dict) -> str:
    return "ANEEL" if "Agência Nacional de Energia Elétrica" in ato["orgao"] else "MME"


# ============== MENSAGEM ==============

_SIGLAS = {"mme", "gm", "se", "sntep", "snee", "snpgb", "sngm", "sngmtm", "aneel", "ansn", "cnpe", "cmse",
           "cgpal", "epe", "ccee", "ons", "enbpar", "cprm", "dpog", "spe", "sgm", "s.a."}
_NUM = re.compile(r"\bn\s*[ºo°]\s*\.?\s*(?=\d)", re.IGNORECASE)


def _sigla(palavra: str) -> bool:
    partes = [p for p in re.split(r"[/,\-]", palavra.lower()) if p]
    # "se" sozinho é a palavra; só em "SE/MME" é a Secretaria Executiva
    return any(p in _SIGLAS and p != "se" for p in partes) and all(p in _SIGLAS or p.isdigit() for p in partes)


def cabecalho(ato: dict) -> str:
    """'DESPACHO Nº 4.440, DE 24 DE NOVEMBRO DE 2026' → 'Despacho nº 4.440, de 24 de
    novembro de 2026:'. Sem data no título (despacho decisório, retificação), entra
    a da publicação."""
    t = " ".join(ato["titulo"].split()).rstrip(" .:")
    t = " ".join(p.upper() if _sigla(p) else p.lower() for p in t.split())
    t = _NUM.sub("nº ", t)
    # Erros de digitação comuns na fonte (medidos em 1.009 títulos, set-nov/2026)
    t = re.sub(r"\s+,", ",", t).replace("°", "º")
    t = re.sub(r"\s*\(\*\)$", " (*)", t)                                    # "2026(*)" = republicado
    if not re.search(r"\bnº \d", t):
        t = re.sub(r"^([^\W\d_]+(?: [^\W\d_]+)?)(?<! de) (\d[\d.]*)(?=[, ])", r"\1 nº \2", t)  # "despacho 3.760"
    t = re.sub(r"(\d),?\s+(?:de\s+)?(\d{1,2}º?)\s+(?:de\s+)?([a-zç]{4,9})\s+(?:de\s+)?(\d{4})(?=$| \(\*\))",
               r"\1, de \2 de \3 de \4", t)                                 # "de" ou vírgula esquecidos
    t = t[:1].upper() + t[1:]
    t = re.sub(r"^((?:Despacho|Portaria|Resolução|Instrução)) (decisório|normativa|autorizativa|homologatória|"
               r"interministerial|conjunta|administrativa)", lambda m: f"{m[1]} {m[2].capitalize()}", t)
    if not re.search(r"\bde\s+\d{4}(?: \(\*\))?$", t):
        t += f" (DOU de {ato['data']})"
    return t + ":"


def _prompt(ato: dict) -> str:
    return (
        "Você é um analista do setor elétrico brasileiro resumindo um ato do Diário Oficial para um colega.\n\n"
        "REGRAS:\n"
        "- 1 a 3 frases em português, texto corrido, sem markdown, sem título e sem listas.\n"
        "- COMECE pelo verbo da decisão (Autoriza, Aprova, Nega, Homologa, Libera, Altera, Abre consulta…). "
        "NÃO repita o tipo, o número nem a data do ato: eles já estão no cabeçalho da mensagem.\n"
        "- Diga o que foi decidido, para quem e com quais valores, potências, prazos e datas.\n"
        "- Cite empresas, usinas e processos pelo nome. Use SÓ o que está no texto; não invente nem conclua.\n"
        "- Pule o boilerplate jurídico ('no uso de suas atribuições', 'tendo em vista o que consta').\n\n"
        f"Título: {ato['titulo']}\nÓrgão: {ato['orgao']}\n"
        + (f"Ementa: {ato['ementa']}\n" if ato["ementa"] else "")
        + f"\nTexto do ato:\n{ato['texto'][:8000]}\n\nResumo:"
    )


def _limpa(s: str) -> str:
    s = re.sub(r"\*\*|__|^#+\s*", "", s or "", flags=re.MULTILINE)
    return " ".join(re.sub(r"^\s*resumo\s*:\s*", "", s, flags=re.IGNORECASE).split())


def trecho(ato: dict, limite: int = 500) -> str:
    """Sem o Gemini: a ementa ou a parte decisória (depois de 'resolve:'/'decide:'),
    nunca o preâmbulo. O extrativo do histórico pegava frases soltas."""
    base = " ".join((ato["ementa"] or "").split())
    if not base:
        t = " ".join(ato["texto"].split())
        # O corpo do XML repete o título no começo; e o "Decisão:" da ANEEL vale mais
        # que um "resolve" que apareça antes, dentro do preâmbulo.
        m = (re.search(r"\bDecis[ãa]o\s*:\s*", t)
             or re.search(r"\b(?:resolve|decide|torna\s+p[úu]blic[oa])\b\s*(?:que\s*)?[:,]?\s*(?:\([ivx]+\)\s*)?", t, re.IGNORECASE))
        base = t[m.end():] if m and len(t) - m.end() > 30 else t
    if len(base) > limite:
        base = base[:base.rfind(" ", 0, limite)].rstrip(",;:. ") + "…"
    return base


# ============== TRAVA CONTRA RESUMO INVENTADO ==============
# Em 01/12/2026, com o texto cortado na entrada, o Gemini trocou a usina de um
# despacho e disse "autoriza a continuidade" de uma concessão EXTINTA. Todo número,
# nome próprio e o sentido da decisão têm que estar no texto do ato. Na dúvida,
# reprova: o preço de um falso alarme é só mandar o trecho original. A trava não
# pega tudo (ex.: dois nomes certos com os papéis trocados).

_LIVRES = {"aneel", "mme", "dou", "ministerio", "minas", "energia", "agencia", "nacional", "brasil",
           "uniao", "diario", "oficial"}
# 1ª palavra do resumo → o que precisa aparecer no texto (padrão: as 4 primeiras letras)
_VERBOS = {"nega": ("neg", "indefer", "nao dar provimento"), "indefere": ("indefer", "neg"),
           "rejeita": ("rejeit", "neg", "nao conhec"), "extingue": ("extin", "exting"), "extinta": ("extin",),
           "abre": ("abert", "abr", "consulta publica", "audiencia publica", "tomada de subsidio"),
           "mantem": ("mant", "negar", "nao conhec"), "define": ("defin", "estabelec", "fix"),
           "estabelece": ("estabelec", "defin", "fix"), "fixa": ("fix", "estabelec"),
           "reconhece": ("reconhec",), "concede": ("conced", "dar provimento", "defer"),
           "divulga": ("divulg", "public"), "torna": ("torn",), "libera": ("liber",)}
_CONTRA = r"indefer|\bnega(?:r|do|da)?\b|nao conhec|extint|extingu|caducid|cancel|\banul|suspend|suspens|rejeit"


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", (s or "").replace("º", "").replace("ª", ""))
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).lower().split())


def sem_apoio(res: str, ato: dict) -> list:
    """O que está no resumo e não está no ato. Lista vazia = aprovado."""
    base = _norm(" ".join((ato["titulo"], ato["orgao"], ato["ementa"], ato["texto"], ato["data"])))
    corpo = _norm(f"{ato['ementa']} {ato['texto']}")
    ruins = []
    for n in re.findall(r"\d[\d.,/\-]*", _norm(res)):
        n = n.rstrip(".,/-")
        if not re.search(rf"(?<!\d){re.escape(n)}(?!\d)", base):
            ruins.append(n)
    palavras = set(re.findall(r"[a-z0-9]+", base))
    for frase in re.split(r"(?<=[.!?;])\s+", res):
        for p in re.findall(r"[^\W\d_][\w&.\-]*", frase)[1:]:  # 1ª palavra da frase: maiúscula normal
            if p[0].isupper() and len(p) >= 3:
                for pedaco in re.findall(r"[a-z0-9]+", _norm(p)):
                    if len(pedaco) >= 3 and pedaco not in palavras and pedaco not in _LIVRES:
                        ruins.append(p)
    inicio = re.findall(r"[a-z]+", _norm(res))
    if inicio:
        # "Resolução Autorizativa" e "…Permissões e Autorizações…" não são decisão de autorizar
        decisao = re.sub(r"autorizativ\w*|permissoes e autorizacoes", "", corpo)
        if not any(v in decisao for v in _VERBOS.get(inicio[0], (inicio[0][:4],))):
            ruins.append(f"verbo '{inicio[0]}'")
    if re.search(_CONTRA, corpo) and not re.search(_CONTRA + r"|revog|nao ", _norm(res)):
        ruins.append("o ato nega/extingue/suspende e o resumo não diz")
    return list(dict.fromkeys(ruins))


def resumo(ato: dict) -> str:
    motivo = "o resumo automático estava fora do ar"
    if os.environ.get("GEMINI_API_KEY"):
        try:
            extra = ""
            for _ in range(2):
                r = _limpa(gemini_util.generate(_prompt(ato) + extra, max_output_tokens=400, temperature=0.0) or "")
                if len(r) <= 20:
                    break
                ruins = sem_apoio(r, ato)
                if not ruins:
                    return r[:1500]
                print(f"[dou_telegram] resumo reprovado ({cabecalho(ato)}): {ruins}", file=sys.stderr)
                motivo = "o resumo automático não bateu com o texto"
                extra = ("\n\nSua resposta anterior foi recusada porque isto não está no texto do ato: "
                         f"{', '.join(ruins)}. Refaça usando apenas nomes, números e decisões do texto.")
        except gemini_util.GeminiCircuitOpen:
            pass
    t = trecho(ato)
    return f"{t}\n(trecho do ato: {motivo})" if t else "Ato sem texto no XML, ver no link."


def mensagem(ato: dict) -> tuple:
    """(cabeçalho, corpo, link)"""
    niveis = ato["orgao"].split("/")
    area = niveis[2] if fonte(ato) == "ANEEL" and len(niveis) > 2 else (niveis[1] if len(niveis) > 1 else "")
    area = " ".join(area.split())
    origem = "ANEEL" + (f" · {area}" if area else "") if fonte(ato) == "ANEEL" else "MME" + (f" · {area}" if area else "")
    return cabecalho(ato), f"{resumo(ato)}\n\n{origem} · DOU de {ato['data']}", ato["link"] or None


# ============== CICLO ==============

def _dias(st: dict) -> list:
    """Hoje + dias recentes ainda não fechados. Na 1ª run, só hoje (não despeja
    o passado). Um dia fecha quando foi lido por completo depois de acabar."""
    hoje = agora().date()
    if not st.get("desde"):
        st["desde"] = hoje.isoformat()
    # hoje primeiro: um dia antigo com problema na fonte não segura o DOU de hoje
    dias = [(hoje - timedelta(days=n)).isoformat() for n in range(DIAS_ATRAS + 1)]
    return [d for d in dias if d >= st["desde"] and not st["edicoes"].get(f"{d} fim")]


def _pendentes(st: dict, dia: str, secao: str, sessao: list) -> list:
    """Atos ainda não enviados da edição. Baixa só o que precisa; sessao = [Session]
    preguiçosa (um login por ciclo, e só se houver download)."""
    ed = st["edicoes"].setdefault(f"{dia} {secao}", {})
    hoje = dia == agora().date().isoformat()
    espera = INTERVALO_EXTRA_MIN if (secao == "DO1E" or ed.get("ok")) else INTERVALO_DO1_MIN
    cache = CACHE_DIR / f"{dia}-{secao}.zip"
    # DO1 lida e toda enviada não muda mais. A extra pode ganhar atos ao longo do dia.
    if ed.get("ok") and (secao == "DO1" or not hoje and ed.get("lida_depois")):
        return []
    reler = not cache.exists() and ed.get("pendente")  # runner novo, no meio do lote
    if reler or _minutos_desde(ed.get("lida")) >= espera:
        if not sessao:
            sessao.append(_login())
        conteudo = _baixar(sessao[0], dia, secao)
        ed["lida"] = agora().isoformat(timespec="seconds")
        ed["existe"] = conteudo is not None
        if not hoje:
            ed["lida_depois"] = True
        if conteudo is None:
            return []
        CACHE_DIR.mkdir(exist_ok=True)
        cache.write_bytes(conteudo)
    elif not cache.exists():
        return []
    novos = [a for a in parse_zip(cache.read_bytes()) if a["id"] not in st["enviados"]]
    ed["pendente"] = len(novos)
    if not novos:
        ed["ok"] = True
    return novos


def ciclo(st: dict) -> int:
    enviados, sessao = 0, []
    for dia in _dias(st):
        faltam = 0
        for secao in SECOES:
            ed_nome = f"{dia} {secao}"
            novos = _pendentes(st, dia, secao, sessao)
            for ato in novos[:CAP_POR_CICLO - enviados]:
                titulo, corpo, link = mensagem(ato)
                if not notify.send_telegram_privado(titulo, corpo, click=link):
                    raise FonteFora("Telegram não aceitou a mensagem (ver log); tento no próximo ciclo")
                st["enviados"][ato["id"]] = dia
                st["edicoes"][ed_nome]["pendente"] -= 1
                enviados += 1
                save_state(st)  # caiu no meio do lote: não repete o que já saiu
            if novos and not st["edicoes"][ed_nome]["pendente"]:
                st["edicoes"][ed_nome]["ok"] = True
            faltam += st["edicoes"][ed_nome].get("pendente") or 0
        if dia < agora().date().isoformat() and not faltam and all(
                st["edicoes"][f"{dia} {s}"].get("lida_depois") or
                (s == "DO1" and st["edicoes"][f"{dia} {s}"].get("ok")) for s in SECOES):
            st["edicoes"][f"{dia} fim"] = {"fim": True}
        if enviados >= CAP_POR_CICLO:
            break
    return enviados


def _avisa_falha(st: dict, erro: str) -> None:
    st.setdefault("falha_desde", agora().isoformat(timespec="seconds"))
    st["falha_ultima"] = agora().isoformat(timespec="seconds")
    print(f"::warning::DOU Telegram: {erro[:180]}")
    hoje = agora().date().isoformat()
    if _minutos_desde(st["falha_desde"]) >= AVISO_FALHA_HORAS * 60 and st.get("avisado") != hoje:
        if notify.send_telegram_privado("⚠️ DOU sem leitura",
                                        f"Mensagens do DOU paradas desde {st['falha_desde'][8:10]}/{st['falha_desde'][5:7]} "
                                        f"{st['falha_desde'][11:16]}.\n{erro[:200]}\nOs atos saem assim que ele voltar "
                                        f"(recupero até {DIAS_ATRAS} dias)."):
            st["avisado"] = hoje


def main():
    if "--zip" in sys.argv[1:]:
        for ato in parse_zip(Path(sys.argv[sys.argv.index("--zip") + 1]).read_bytes()):
            titulo, corpo, link = mensagem(ato)
            print(f"{titulo}\n{corpo}\n{link or ''}\n{'-' * 60}")
        return
    if not (os.environ.get("INLABS_EMAIL") and os.environ.get("INLABS_PASSWORD")):
        print("[dou_telegram] sem INLABS_EMAIL/INLABS_PASSWORD, nada a fazer")
        return
    if not HORA_INICIO <= agora().hour < HORA_FIM:
        return
    st = load_state()
    if st.get("falha_ultima") and _minutos_desde(st["falha_ultima"]) < ESPERA_ERRO_MIN:
        return
    try:
        n = ciclo(st)
        for k in ("falha_desde", "falha_ultima", "avisado"):
            st.pop(k, None)
        print(f"[dou_telegram] {n} mensagens")
    except Exception as e:  # o estado é salvo mesmo assim (o que já saiu não repete)
        _avisa_falha(st, f"{type(e).__name__}: {e}" if not isinstance(e, FonteFora) else str(e))
    save_state(st)


if __name__ == "__main__":
    main()
