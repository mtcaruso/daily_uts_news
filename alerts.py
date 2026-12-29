"""
Sistema de alertas. Roda a cada 30min via GitHub Actions, checa news/DOU
contra config (alerts_config.py) + ranking (nota do Top do Dia) + consultas
públicas do MME, e envia push via notify.py (ntfy + Telegram + WhatsApp).

State commitado em alerts_state.json (próximo run não realerta o mesmo item).

NOTA: a detecção de Fato Relevante/Comunicado em TEMPO REAL é do cvm_realtime.py
(scraper RAD direto). A antiga camada CVM via CSV anual foi REMOVIDA daqui —
tinha ~6 dias de atraso e era redundante com o realtime (mesmo state['cvm']).
"""
# digest.py lê env vars no top — define dummies antes de importar
import os
os.environ.setdefault("RESEND_API_KEY", "_unused_by_alerts")
os.environ.setdefault("DIGEST_TO", "_unused_by_alerts")

import hashlib
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import notify
from alerts_config import CONFIG
from digest import fetch_source as fetch_news
from dou_mme import collect as dou_collect
from dou_mme import link_for as dou_link
from sources import SOURCES as NEWS_SOURCES

STATE_FILE = Path("alerts_state.json")

# Quantos IDs por categoria manter em state (evita arquivo crescer infinito)
STATE_CAP = 2000
# Limite de pushes por run (evita inundar o celular se config muda muito)
PUSH_CAP_PER_RUN = 25
# Nota mínima do ranking pra notificar uma notícia (faixa "verde" do Top do Dia)
SCORE_THRESHOLD = 60


class FonteFora(Exception):
    """A fonte não respondeu (ou veio sem conteúdo). Antes cada alerta só
    escrevia no log e devolvia 0, igual a "nada novo": uma fonte cega ficava
    muda sem ninguém saber. O main registra em state['saude'] e avisa."""


# ============== STATE ==============
def load_state() -> dict:
    default = {"news": [], "dou": [], "cvm": [], "news_score": []}
    if STATE_FILE.exists():
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        for k in default:
            st.setdefault(k, [])
        return st
    return default


def save_state(state: dict) -> None:
    for key in state:
        if isinstance(state[key], list):  # mme_cp é dict (por id de CP)
            state[key] = state[key][-STATE_CAP:]
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def _load_json(path: str, default):
    p = Path(path)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


# ============== COLETA (uma vez, compartilhada) ==============
def collect_news() -> list:
    """Fetch de todas as fontes UMA vez. Retorna lista de (src_name, item)."""
    out = []
    for src in NEWS_SOURCES:
        try:
            for it in fetch_news(src):
                out.append((src["name"], it))
        except Exception as e:
            print(f"[news/{src['name']}] erro: {e}", file=sys.stderr)
    return out


# ============== MATCHING ==============
def text_matches(text: str, keywords: list) -> bool:
    """Match se QUALQUER keyword bater. Cada keyword: str (substring) ou
    list[str] (AND lógico de todos). Ex.: ["LRCAP", ["fato relevante","Eletrobras"]]."""
    if not text or not keywords:
        return False
    text_lower = text.lower()
    for k in keywords:
        if isinstance(k, str):
            if k.lower() in text_lower:
                return True
        elif isinstance(k, (list, tuple)):
            if all(kw.lower() in text_lower for kw in k):
                return True
    return False


# ============== NEWS (por keyword) ==============
def alert_news(news_items: list, config: dict, state: dict, dry: bool) -> int:
    """Notícias que casam keywords. State['news'] guarda só os já ALERTADOS."""
    keywords = config.get("news_keywords", [])
    if not keywords:
        return 0
    alerted = set(state.get("news", []))
    new_matches = []
    for src_name, item in news_items:
        link = item["link"]
        if link in alerted:
            continue
        if not text_matches(item["title"], keywords):
            continue
        new_matches.append((src_name, item))
        alerted.add(link)

    if not dry:
        for src_name, item in new_matches[:PUSH_CAP_PER_RUN]:
            notify.send(f"📰 {src_name}", item["title"], click=item["link"], tags=["newspaper"])

    state["news"] = list(alerted)[-STATE_CAP:]
    print(f"[news] {len(new_matches)} alertas novos")
    return len(new_matches)


# ============== NEWS (por NOTA / ranking) ==============
def alert_news_score(news_items: list, state: dict, dry: bool) -> int:
    """Notifica notícias cujo SCORE (mesma lógica do Top do Dia) supera
    SCORE_THRESHOLD. Dedup com state['news_score'] E state['news'] (não duplica
    com o alerta por keyword)."""
    try:
        from news_ranking import rank_news, extract_regulatory_entities
    except Exception as e:
        print(f"[news_score] news_ranking indisponível: {e}", file=sys.stderr)
        return 0

    # watch terms = watchlist.json (mesma lista da UI)
    wl = _load_json("watchlist.json", [])
    watch_terms = wl if isinstance(wl, list) else (wl.get("terms", []) if isinstance(wl, dict) else [])

    # entidades regulatórias do dia (DOU + ANEEL aux) — signal 'regulatory'
    dou_items = (_load_json("dou_history.json", {}) or {}).get("items", []) or []
    aneel_items = (_load_json("aneel_aux_history.json", {}) or {}).get("items", {}) or {}
    try:
        reg_entities = extract_regulatory_entities(aneel_items, dou_items)
    except Exception:
        reg_entities = set()

    # resumos + fonte do news_history pra enriquecer o score
    hist_items = (_load_json("news_history.json", {}) or {}).get("items", {}) or {}

    # dedup por link, enriquecendo com summary/source
    by_link = {}
    for src_name, it in news_items:
        link = it["link"]
        if link in by_link:
            continue
        h = hist_items.get(link, {})
        by_link[link] = {
            "title": it["title"], "link": link, "published": it["published"],
            "summary": h.get("summary") or "", "source": h.get("source") or src_name,
        }
    items = list(by_link.values())
    if not items:
        return 0

    ranked = rank_news(items, watch_terms, regulatory_entities=reg_entities,
                       top_n=200, min_score=SCORE_THRESHOLD)

    already = set(state.get("news_score", [])) | set(state.get("news", []))
    new_matches = [it for it in ranked if it.get("link") and it["link"] not in already]

    if not dry:
        for it in new_matches[:PUSH_CAP_PER_RUN]:
            score = round(it.get("_score", 0))
            notify.send(
                f"🔥 Top notícia · nota {score}",
                it.get("title", ""),
                click=it.get("link"),
                priority="high",
                tags=["fire"],
            )

    seen = set(state.get("news_score", []))
    seen.update(it["link"] for it in new_matches)
    state["news_score"] = list(seen)[-STATE_CAP:]
    print(f"[news_score] {len(new_matches)} alertas novos (nota>={SCORE_THRESHOLD})")
    return len(new_matches)


# ============== DOU ==============
def alert_dou(config: dict, state: dict, dry: bool) -> int:
    """State['dou'] guarda apenas items já alertados."""
    keywords = config.get("dou_keywords", [])
    if not keywords:
        return 0
    today = datetime.now().strftime("%d-%m-%Y")
    try:
        hits = dou_collect(today, with_summary=False)
    except Exception as e:
        print(f"[dou] erro: {e}", file=sys.stderr)
        return 0

    alerted = set(state.get("dou", []))
    new_matches = []
    for hit in hits:
        hit_id = hit.get("urlTitle") or hit.get("id") or hit.get("href", "")
        if not hit_id or hit_id in alerted:
            continue
        text = f"{hit.get('title', '')} {hit.get('content', '')}"
        if not text_matches(text, keywords):
            continue
        new_matches.append(hit)
        alerted.add(hit_id)

    if not dry:
        for hit in new_matches[:PUSH_CAP_PER_RUN]:
            notify.send(
                "🏛️ DOU",
                hit.get("title", "(sem título)"),
                click=dou_link(hit),
                tags=["classical_building"],
            )

    state["dou"] = list(alerted)[-STATE_CAP:]
    print(f"[dou] {len(new_matches)} alertas novos")
    return len(new_matches)


# ============== MME CONSULTAS PÚBLICAS ==============
# API JSON pública que o próprio site (Angular) usa; ordenada por id desc.
MME_CP_API = ("https://consultas-publicas.mme.gov.br/consulta-publica/v1/public/"
              "listagem-sem-filtros?pageNumber=0&pageSize=40&sortBy=id&sortDirection=desc")
MME_CP_SITE = "https://consultas-publicas.mme.gov.br/"
# Só energia elétrica (a pedido, 07/10/2026): fora petróleo/gás/biocombustíveis
# (SNPGB; SPG é o nome antigo) e mineração (SGM). Denylist DE PROPÓSITO: o campo
# área é bagunçado (SNEE, SE, "Secretaria Executiva", DPUE, LEGADO…) — área
# nova/renomeada alerta em vez de sumir calada.
MME_CP_EXCLUDED_AREAS = {"SNPGB", "SPG", "SGM"}


def mme_cp_biometano(cp: dict) -> bool:
    """CP do MME que trata de biometano (pedido de 14/12/2026): título, assunto ou
    nome de algum arquivo. A CP 234 (metas de GEE do gás natural) só cita no nome
    dos arquivos ("AIR - BIOMETANO"). Essas entram mesmo da SNPGB."""
    partes = [cp.get("titulo"), cp.get("assuntoResumido")]
    partes += [a.get("titulo") for a in cp.get("arquivosConsultasPublicas") or [] if not a.get("deletar")]
    return "biometano" in _sem_acento(" ".join(p or "" for p in partes))


def _sem_acento(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def alert_mme_cp(state: dict, dry: bool) -> int:
    """CP nova, prazo alterado/reaberta e documento novo em CP existente.

    State['mme_cp'] = {id: {"fim", "status", "docs": [ids de arquivo]}} de TODAS
    as CPs da janela (inclusive áreas excluídas). Sem ele (1ª run ou state
    perdido) só semeia, em silêncio. "Nova" exige id > maior id já visto —
    um retorno parcial da API nunca vira enxurrada de CPs antigas."""
    try:
        r = requests.post(MME_CP_API, json={}, timeout=30)
        r.raise_for_status()
        cps = r.json().get("content") or []
    except Exception as e:
        raise FonteFora(f"API do MME: {e}") from e

    seen = state.get("mme_cp")
    seed = not isinstance(seen, dict) or not seen
    seen = {} if seed else dict(seen)  # cópia: exceção no meio não suja o state
    max_seen = max((int(k) for k in seen), default=0)

    msgs = []
    for cp in cps:
        if cp.get("isDeleted"):
            continue
        key = str(cp["id"])
        docs = {a["id"]: (a.get("titulo") or "").strip()
                for a in cp.get("arquivosConsultasPublicas") or [] if not a.get("deletar")}
        cur = {"fim": cp.get("dtFim"), "status": cp.get("status"), "docs": sorted(docs)}
        prev = seen.get(key)
        seen[key] = cur
        area = (cp.get("area") or "").split("/")[0].strip().upper()
        bio = mme_cp_biometano(cp)
        if seed or (area in MME_CP_EXCLUDED_AREAS and not bio):
            continue
        # Biometano de área fora (SNPGB): só o Telegram dele (escolha de 14/12/2026)
        so_dono = area in MME_CP_EXCLUDED_AREAS
        num = f"CP MME nº {cp['id']}"
        titulo = (cp.get("titulo") or "").strip()[:250]
        icone = lambda i: "🌱" if bio else i
        if prev is None:
            if cp["id"] > max_seen:
                msgs.append((f"{icone('🗳️')} {num} · nova",
                             f"{titulo}\nContribuições até {cp.get('dtFim')} · {cp.get('area')}", so_dono))
            continue
        if prev.get("fim") != cur["fim"]:
            reaberta = prev.get("status") != "ABERTA" and cur["status"] == "ABERTA"
            msgs.append((f"{icone('⏳')} {num} · {'reaberta' if reaberta else 'prazo alterado'}",
                         f"{titulo}\nPrazo: {prev.get('fim')} → {cur['fim']}", so_dono))
        novos = [docs[d] for d in cur["docs"] if d not in set(prev.get("docs", []))]
        if novos:
            lista = "\n".join(f"• {t[:120]}" for t in novos[:5])
            msgs.append((f"{icone('📎')} {num} · {len(novos)} documento{'s' if len(novos) > 1 else ''} novo{'s' if len(novos) > 1 else ''}",
                         f"{titulo}\n{lista}", so_dono))

    if not dry:
        for title, body, so_dono in msgs[:PUSH_CAP_PER_RUN]:
            if so_dono:
                notify.send_telegram_privado(title, body, click=MME_CP_SITE)
            else:
                notify.send(title, body, click=MME_CP_SITE, tags=["ballot_box"], equipe=True)

    state["mme_cp"] = seen
    print(f"[mme_cp] {len(cps)} CPs lidas, {len(msgs)} alertas" + (" (seed silencioso)" if seed else ""))
    return len(msgs)


# ============== ANP CONSULTAS PÚBLICAS (só biometano) ==============
# Pedido de 14/12/2026: consultas, audiências, consultas prévias e tomadas de
# subsídios da ANP que tratam de biometano. Escolhas dele: só o Telegram dele;
# nova, prazo alterado e documento novo (contribuições, relatório, resolução).
# Parser em anp_cp.py. O regulatorio.py lê state['anp_cp']['bio'] (Monitor e
# aba Consultas do clipping), então aqui fica tudo o que o site mostra.
# Margem de 1-5 min: o loop roda de 5 em 5 min e o 3º ciclo cai segundos antes
# dos 15 (com 15 exatos, a leitura saía de 20 em 20; visto em 14/12/2026).
ANP_CP_LEITURA_MIN = 14      # listagens (6 páginas, ~4 s): a ANP publica pouco
ANP_CP_DETALHE_MIN = 55      # página de cada CP de biometano acompanhada (~1 h)
ANP_CP_ACOMPANHA_DIAS = 365  # depois do prazo ainda saem contribuições, relatório e resolução
ANP_CP_DETALHES_POR_RUN = 6  # páginas de consulta lidas por execução (classificar/documentos)


def _corta(t: str, n: int) -> str:
    return t if len(t) <= n else t[:n - 1].rstrip(" ,;") + "…"


def _anp_situacao_dia(it: dict) -> str:
    return it.get("fim") or it.get("audiencia") or f"{it.get('ano', '0000')}-12-31"


def alert_anp_cp(state: dict, dry: bool) -> int:
    """State['anp_cp'] = {"lido_em", "cps": {id: {"bio", "det"}} (todas as da
    listagem), "bio": {id: item + "docs" + "visto_em"} (só biometano, guardadas
    para sempre: é o mapeamento que ele pediu)}. Classifica pelo texto da
    listagem e, para consulta aberta, também pela página dela (o objetivo nem
    sempre diz "biometano"). 1ª leitura (sem state) só semeia, em silêncio."""
    import anp_cp

    brt = timezone(timedelta(hours=-3))
    st = state.get("anp_cp")
    seed = not isinstance(st, dict) or not st.get("cps")
    st = {"cps": {}, "bio": {}} if seed else json.loads(json.dumps(st))  # cópia
    # Trava vale também para tentativa que falhou (ANP fora): não insiste a cada 5 min.
    if not seed and min(_horas_desde(st.get("lido_em")), _horas_desde(st.get("tentativa_em"))) * 60 \
            < ANP_CP_LEITURA_MIN:
        return 0
    agora = datetime.now(brt)
    hoje = agora.strftime("%Y-%m-%d")
    if isinstance(state.get("anp_cp"), dict):  # gravado mesmo se a leitura falhar abaixo
        state["anp_cp"]["tentativa_em"] = st["tentativa_em"] = agora.isoformat(timespec="seconds")
    s = requests.Session()
    itens = []
    for ano in (agora.year, agora.year - 1):
        for lista in anp_cp.LISTAS:
            # Ano corrente sem página (janeiro, até a 1ª consulta do ano): lista vazia
            itens += anp_cp.listar(lista, ano, s, opcional=ano == agora.year)  # FonteFora sobe: fonte cega
    if not any(i["ano"] == str(agora.year - 1) for i in itens):
        raise FonteFora("ANP: listagem sem nenhuma consulta do ano passado (layout mudou?)")

    # Consulta de biometano de dois anos atrás (fora das listagens lidas) ainda
    # dentro do ano de acompanhamento: lê a página dela pelo link guardado.
    corte_acomp = (agora - timedelta(days=ANP_CP_ACOMPANHA_DIAS)).strftime("%Y-%m-%d")
    lidos = {i["id"] for i in itens}
    itens += [{**b, "texto": ""} for b in st["bio"].values()
              if b["id"] not in lidos and _anp_situacao_dia(b) >= corte_acomp]

    # Páginas a ler: 1º as de biometano (documentos, de hora em hora, até um ano
    # depois do prazo), depois as abertas ainda não classificadas pela página.
    bio, fila = {}, []
    for it in itens:
        prev = st["cps"].get(it["id"]) or {}
        bio[it["id"]] = (anp_cp.cita_biometano(f"{it['objetivo']} {it['texto']}") or bool(prev.get("bio"))
                         or it["id"] in st["bio"])
        if bio[it["id"]]:
            if _anp_situacao_dia(it) >= corte_acomp and _horas_desde(prev.get("det")) * 60 >= ANP_CP_DETALHE_MIN:
                fila.append((0, it["id"]))
        elif _anp_situacao_dia(it) >= hoje and not prev.get("det"):
            fila.append((1, it["id"]))
    ler = {i for _, i in sorted(fila)[:ANP_CP_DETALHES_POR_RUN]}
    dets = {}
    for it in itens:
        if it["id"] in ler:
            try:
                dets[it["id"]] = anp_cp.detalhe(it, s)  # None: link não é a página desta CP
            except anp_cp.FonteFora as e:
                print(f"[anp_cp] {it['id']}: {e}", file=sys.stderr)

    msgs, cps = [], {}
    for it in itens:
        prev = st["cps"].get(it["id"])
        det = dets.get(it["id"])
        if det and anp_cp.cita_biometano(det["texto"]):
            bio[it["id"]] = True
        cps[it["id"]] = {"bio": bio[it["id"]],
                         "det": agora.isoformat(timespec="seconds") if it["id"] in dets else (prev or {}).get("det")}
        if not bio[it["id"]]:
            continue

        antigo = st["bio"].get(it["id"])
        docs = (antigo or {}).get("docs", [])
        docs_antes = {d["k"]: d.get("visto_em") for d in docs}
        if det:
            # 1ª leitura da página: os documentos já existiam (sem data de "visto")
            docs = [{**d, "visto_em": docs_antes[d["k"]] if d["k"] in docs_antes else (hoje if docs_antes else None)}
                    for d in det["docs"]]
        # Prazo que some numa leitura (texto da listagem mudou) não apaga o anterior
        for k in ("fim", "audiencia", "inicio"):
            if not it[k] and (antigo or {}).get(k):
                it[k] = antigo[k]
        st["bio"][it["id"]] = {**{k: v for k, v in it.items() if k != "texto"}, "docs": docs,
                               "visto_em": (antigo or {}).get("visto_em") or (None if seed else hoje)}
        if seed:
            continue

        rot = f"ANP · {it['sigla']} {it['numero']}"
        prazo = " · ".join(filter(None, [
            f"contribuições até {it['fim'][8:]}/{it['fim'][5:7]}/{it['fim'][:4]}" if it["fim"] else "",
            f"audiência {it['audiencia'][8:]}/{it['audiencia'][5:7]}" if it["audiencia"] else ""]))
        objetivo = _corta(it["objetivo"], 400)
        if not antigo:
            # Já existia sem ser de biometano (classificada só agora pela página)
            # e já encerrada: entra no site, sem alerta.
            if prev is None or _anp_situacao_dia(it) >= hoje:
                msgs.append((f"🌱 {rot} · nova", f"{objetivo}\n{prazo}".strip(), it["link"]))
            continue
        if (antigo.get("fim"), antigo.get("audiencia")) != (it["fim"], it["audiencia"]):
            de = " · ".join(filter(None, [
                f"contribuições até {antigo['fim'][8:]}/{antigo['fim'][5:7]}" if antigo.get("fim") else "",
                f"audiência {antigo['audiencia'][8:]}/{antigo['audiencia'][5:7]}" if antigo.get("audiencia") else ""]))
            msgs.append((f"🌱 {rot} · prazo alterado", f"{_corta(objetivo, 250)}\nAntes: {de or '—'}\nAgora: {prazo}", it["link"]))
        novos = [d for d in docs if d["k"] not in docs_antes] if det and docs_antes else []
        if novos:
            lista = "\n".join(f"• {d['t'][:120]}" for d in novos[:6]) + \
                (f"\n…e mais {len(novos) - 6}" if len(novos) > 6 else "")
            msgs.append((f"🌱 {rot} · {len(novos)} documento{'s' if len(novos) > 1 else ''} novo{'s' if len(novos) > 1 else ''}",
                         f"{_corta(objetivo, 250)}\n{lista}", it["link"]))

    if not dry:
        for title, body, link in msgs[:PUSH_CAP_PER_RUN]:
            notify.send_telegram_privado(title, body, click=link)
    # Só as consultas da listagem atual (ano corrente e anterior); as de biometano
    # ficam em "bio" para sempre. Uma que volte à listagem depois de sumir não
    # realerta: "nova" exige não estar em "bio".
    st["cps"] = cps
    st["lido_em"] = agora.isoformat(timespec="seconds")
    state["anp_cp"] = st
    print(f"[anp_cp] {len(itens)} consultas lidas, {len(st['bio'])} de biometano, {len(dets)} páginas, "
          f"{len(msgs)} alertas" + (" (seed silencioso)" if seed else ""))
    return len(msgs)


# ============== ARSESP (saneamento / Sabesp) ==============
# Site novo desde 22/12/2026 (sem API): a leitura das páginas fica no arsesp.py.
# Só saneamento, sem item de outra concessionária nem de resíduos sólidos (a
# pedido, 07/10/2026), a não ser que também cite a Sabesp. Denylist de propósito:
# concessionária nova alerta em vez de sumir calada.
_ARSESP_OUTRAS = re.compile(
    r"brk|saneaqua|mairinque|gertrudes|\bsaeg\b|guaratinguet"
    r"|res[ií]duos\s+s[oó]lidos|smrsu|limpeza\s+urbana",
    re.IGNORECASE,
)
ARSESP_RECENTE_DIAS = 60   # encerrada há até N dias: guarda os documentos (o painel mostra 30)
ARSESP_PAGS_RECENTE_H = 1  # tabela com mais de 10 documentos: relê as páginas seguintes…
ARSESP_PAGS_ANTIGA_H = 24  # …de hora em hora; na consulta antiga, 1x por dia (relatório final)
ARSESP_PAGS_POR_RUN = 2    # cada página dessas leva de 1 a 15s


def _arsesp_no_escopo(it: dict) -> bool:
    # A área vem suja: a AP 07/2026 (Fator X do saneamento) está como "Gás Canalizado".
    area, assunto = it.get("area") or "", it.get("assunto") or ""
    if not re.match(r"\s*san", area, re.IGNORECASE) and "saneamento basico" not in _sem_acento(assunto):
        return False
    return "sabesp" in assunto.lower() or not _ARSESP_OUTRAS.search(assunto)


def _arsesp_fixadas() -> set:
    """Ids das CP/AP fixadas no projetos_watch.txt ('ARSESP | CP 17/2026; AP 07/2026 | …')."""
    try:
        linhas = Path("projetos_watch.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    return {f"arsesp-{t.lower()}-{int(n):02d}-{ano}" for l in linhas if re.match(r"\s*ARSESP\s*\|", l, re.IGNORECASE)
            for t, n, ano in re.findall(r"\b(CP|AP)\s*(\d+)\s*/\s*(\d{4})", l.split("|")[1], re.IGNORECASE)}


def alert_arsesp(state: dict, dry: bool) -> int:
    """CP/AP nova de saneamento e documentos novos (deliberação, nota técnica,
    contribuições…) agrupados por CP/AP. Sem alerta de prazo (escolha do user).

    State['arsesp'] = {"lido_em", "ant_em" (página do ano anterior), "itens": {id:
    consulta de saneamento (ou fixada) + "docs" (só as recentes e as fixadas; o
    regulatorio.py lê daqui)}, "vistos": {id: [início do código de cada documento]},
    "pags": {id: {"em", "n"}} (última leitura das páginas seguintes da tabela;
    "pend" = já existiam na semente e faltam ler)}.

    Sem "itens" (1ª leitura do site novo) semeia em silêncio, menos o que entrou no
    site depois que a leitura antiga parou (state['saude'])."""
    import arsesp

    agora = datetime.now(timezone.utc) - timedelta(hours=3)
    iso, hoje = datetime.now(timezone.utc).isoformat(timespec="seconds"), agora.strftime("%Y-%m-%d")
    st = state.get("arsesp") or {}
    seed = not st.get("itens")
    st = {"itens": {}, "vistos": {}, "pags": {}} if seed else json.loads(json.dumps(st))  # cópia
    corte = "9999"  # na semente, documento até aqui já era conhecido
    if seed and (state.get("arsesp") or {}).get("item_seed"):
        desde = ((state.get("saude") or {}).get("ARSESP") or {}).get("desde")
        if desde:
            corte = (agora - timedelta(hours=_horas_desde(desde))).strftime("%Y-%m-%dT%H:%M")
    recente = (agora - timedelta(days=ARSESP_RECENTE_DIAS)).strftime("%Y-%m-%d")
    fixadas = _arsesp_fixadas()
    s = requests.Session()

    # Ano corrente a cada ciclo; o anterior, de hora em hora ou enquanto tiver algo aberto.
    ano, lidos = agora.year, []
    anterior = _horas_desde(st.get("ant_em")) >= 1 or any(
        i["numero"].endswith(str(ano - 1)) and (i.get("fim") or "") >= hoje for i in st["itens"].values())
    try:
        for a in [ano] + ([ano - 1] if anterior else []):
            for sigla in arsesp.LISTAS:
                achados = arsesp.listar(sigla, a, s)
                if not achados and (a < ano or any(i["sigla"] == sigla and i["numero"].endswith(str(a))
                                                   for i in st["itens"].values())):
                    raise arsesp.Fora(f"página de {sigla} {a} sem nenhuma consulta (layout mudou?)")
                lidos += achados
    except arsesp.Fora as e:
        raise FonteFora(str(e)) from e
    if anterior:
        st["ant_em"] = iso
    itens = [i for i in lidos if _arsesp_no_escopo(i) or i["id"] in fixadas]

    # Páginas seguintes da tabela de documentos (as contribuições entram no fim).
    fila = []
    for it in itens:
        if not it["paginas"]:
            continue
        p = st["pags"].get(it["id"]) or {}
        limite = ARSESP_PAGS_RECENTE_H if (it["fim"] or hoje) >= recente else ARSESP_PAGS_ANTIGA_H
        if p.get("n") != max(it["paginas"]) or _horas_desde(p.get("em")) >= limite:
            fila.append(((it["fim"] or hoje) < recente, p.get("em") or "", it["id"]))
    completas = set()
    for _, _, i in sorted(fila)[:ARSESP_PAGS_POR_RUN]:
        it = next(x for x in itens if x["id"] == i)
        try:
            it["docs"] = arsesp.completa_docs(it, s)
            completas.add(i)
        except arsesp.Fora as e:
            print(f"::warning::ARSESP: {str(e)[:150]}")

    msgs = []
    for it in sorted(itens, key=lambda i: (i["numero"][-4:], i["numero"], i["sigla"])):  # mais antiga primeiro
        i, antes = it["id"], st["itens"].get(it["id"])
        vistos = set(st["vistos"].get(i, []))
        guardar = (it["fim"] or hoje) >= recente or i in fixadas
        # Páginas que já existiam na semente e ainda não tinham sido lidas: em silêncio.
        semeia_pags = i in completas and bool((st["pags"].get(i) or {}).get("pend"))
        guardados = {d["k"]: d for d in (antes or {}).get("docs", [])}
        docs, novos = [], []
        for d in it["docs"]:
            novo = d["k"][:8] not in vistos
            g = guardados.get(d["k"]) or {}
            data = g.get("data") or (arsesp.criado_em(d, s) if guardar or (novo and not seed) else None)
            silencioso = bool(g.get("silencioso")) if not novo else semeia_pags or (seed and (data or "") <= corte)
            if novo and not silencioso:
                novos.append(d["t"])
            docs.append({"k": d["k"], "t": d["t"][:200], "u": d["u"], "data": data or (None if silencioso else hoje),
                         **({"silencioso": True} if silencioso else {})})
        # Leitura só da 1ª página: mantém os documentos das outras, já conhecidos.
        docs += [d for k, d in guardados.items() if k not in {x["k"] for x in docs}]
        st["vistos"][i] = sorted(vistos | {d["k"][:8] for d in docs})
        if i in completas:
            st["pags"][i] = {"em": iso, "n": max(it["paginas"])}
        elif seed and it["paginas"]:
            st["pags"][i] = {"em": None, "n": max(it["paginas"]), "pend": True}
        nova = antes is None and (not seed or (bool(docs) and len(novos) == len(docs)))
        datas = [d["data"][:10] for d in docs if d.get("data")]
        st["itens"][i] = {k: it[k] for k in ("id", "sigla", "numero", "area", "assunto", "inicio", "fim", "hora", "link")}
        st["itens"][i].update(publicado=(antes or {}).get("publicado") or it["inicio"] or min(datas, default=None),
                              docs=docs if guardar else [])
        if not _arsesp_no_escopo(it):
            continue

        br = lambda d: f"{d[8:10]}/{d[5:7]}/{d[:4]}" if d else "?"
        rotulo = f"{'Audiência' if it['sigla'] == 'AP' else 'Consulta'} Pública nº {it['numero']}"
        if nova:
            quando = (f"Audiência em {br(it['fim'])}" + (f" {it['hora']}" if it["hora"] else "") if it["sigla"] == "AP"
                      else f"Contribuições: {br(it['inicio'])} a {br(it['fim'])}")
            msgs.append((f"💧 ARSESP · {rotulo}", f"{_corta(it['assunto'], 300)}\n{quando}", it["link"]))
        elif novos:
            n = len(novos)
            lista = "\n".join(f"• {t[:100]}" for t in novos[:6]) + (f"\n…e mais {n - 6}" if n > 6 else "")
            msgs.append((f"📎 ARSESP · {rotulo} · {n} documento{'s' if n > 1 else ''} novo{'s' if n > 1 else ''}",
                         f"{_corta(it['assunto'], 120)}\n{lista}", it["link"]))

    if not dry:
        for title, body, link in msgs[:PUSH_CAP_PER_RUN]:
            notify.send(title, body, click=link, tags=["droplet"], equipe=True)

    # Só o ano corrente e o anterior (e as fixadas): os mais velhos saem do state.
    for i in [i for i in st["itens"] if int(i[-4:]) < ano - 1 and i not in fixadas]:
        for parte in ("itens", "vistos", "pags"):
            st[parte].pop(i, None)
    st["lido_em"] = iso
    state["arsesp"] = st
    print(f"[arsesp] {len(lidos)} consultas lidas, {len(itens)} de saneamento, {len(completas)} com mais páginas, "
          f"{len(msgs)} alertas" + (" (seed silencioso)" if seed else ""))
    return len(msgs)


# ============== ARSAE-MG (Copasa / Copanor / Gasmig) ==============
# Uma página WordPress (tema Divi) por ano, editada à mão: cada CP é um módulo
# "tabs" com título "Consulta e Audiência Pública nº 70 – Tema" e a lista de
# documentos (preliminares, finais, resolução). Tudo da ARSAE alerta, Gasmig
# inclusive (a pedido, 07/10/2026).
ARSAE_PAGE = "https://www.arsae.mg.gov.br/consultas-publicas-{ano}/"
# Só a data de modificação (resposta minúscula): baixa os ~240KB do HTML só
# quando a página mudou.
ARSAE_MODIFIED = ("https://www.arsae.mg.gov.br/wp-json/wp/v2/pages"
                  "?slug=consultas-publicas-{ano}&_fields=modified_gmt")
_ARSAE_MODULO = re.compile(r'<div id="[^"]*" class="et_pb_module et_pb_tabs')
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


_ARSAE_INTERMEDIARIO = Path(__file__).with_name("certs") / "sectigo_dv_r36.pem"
_arsae_ca_bundle = None


def _arsae_get(url: str, timeout: int):
    """GET com a cadeia TLS consertada. O servidor da ARSAE manda o intermediário
    ERRADO (o antigo, da Valid, depois da renovação de 04/09/2026) e o Python não
    completa a cadeia sozinho (o Windows/curl sim). Bundle = certifi + o
    intermediário certo, guardado em certs/."""
    global _arsae_ca_bundle
    if _arsae_ca_bundle is None:
        import certifi
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="utf-8") as f:
            f.write(Path(certifi.where()).read_text(encoding="utf-8") + "\n"
                    + _ARSAE_INTERMEDIARIO.read_text(encoding="utf-8"))
        _arsae_ca_bundle = f.name
    try:
        return requests.get(url, headers=_UA, timeout=timeout, verify=_arsae_ca_bundle)
    except requests.exceptions.SSLError:
        # Certificado renovado de novo (o atual vence em 03/2027) e a cadeia
        # continua quebrada: página pública e só leitura, então segue sem
        # verificar em vez de ficar cego calado, avisando no log.
        print("[arsae] cadeia TLS quebrada de novo — lendo sem verificação; atualizar certs/", file=sys.stderr)
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        return requests.get(url, headers=_UA, timeout=timeout, verify=False)


def _txt(fragmento: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragmento)).split()).strip(" ;.,")


def _arsae_parse(pagina: str) -> dict:
    """{num: {"titulo", "docs": {href: texto}}}. O índice do ano (módulo sem
    "nº") é pulado; o HTML é cortado no <footer> (senão o último bloco leva os
    links de rodapé: Facebook, Spotify…)."""
    pagina = pagina.split("<footer", 1)[0]
    starts = [m.start() for m in _ARSAE_MODULO.finditer(pagina)]
    out = {}
    for a, b in zip(starts, starts[1:] + [len(pagina)]):
        bloco = pagina[a:b]
        m = re.search(r'et_pb_tabs_controls.*?<a href="#">(.*?)</a>', bloco, re.S)
        titulo = _txt(m.group(1)) if m else ""
        num = re.search(r"n[º°o]\s*(\d+)", titulo)
        if not num:
            continue
        docs = {}
        for href, inner in re.findall(r'<a[^>]+href="([^"#][^"]*)"[^>]*>(.*?)</a>', bloco, re.S):
            href = html.unescape(href)
            docs[href] = docs.get(href) or _txt(inner)  # mesmo link 2x, um sem texto
        out[num.group(1)] = {"titulo": titulo, "docs": docs}
    return out


def _h(href: str) -> str:
    return hashlib.sha1(href.encode()).hexdigest()[:10]  # state enxuto


def alert_arsae(state: dict, dry: bool) -> int:
    """CP/AP nova e documentos novos (agrupados por CP) nas páginas do ano
    atual e do anterior (CP de dezembro ganha documento em janeiro).

    State['arsae'] = {"mod": {ano: modified_gmt}, "cps": {num: [hash de href]}}.
    Sem state → só semeia, em silêncio. Página que muda mas não rende nenhuma
    CP (layout mudou?) não avança "mod": tenta de novo e avisa no log."""
    ano = (datetime.now(timezone.utc) - timedelta(hours=3)).year
    st = state.get("arsae")
    seed = not isinstance(st, dict) or not st
    mod = {} if seed else dict(st.get("mod", {}))
    cps = {} if seed else {k: list(v) for k, v in st.get("cps", {}).items()}

    msgs, falha = [], None  # falha: erro na página do ano atual (vira FonteFora no fim)
    for a in (ano, ano - 1):
        try:
            r = _arsae_get(ARSAE_MODIFIED.format(ano=a), timeout=20)
            lst = r.json() if r.ok else None
        except Exception:
            lst = None  # REST fora → baixa a página do mesmo jeito
        if lst == []:
            continue  # página do ano ainda não existe (início de janeiro)
        atual = lst[0].get("modified_gmt") if lst else None
        if atual and mod.get(str(a)) == atual:
            continue
        try:
            r = _arsae_get(ARSAE_PAGE.format(ano=a), timeout=30)
            if r.status_code == 404:
                continue
            r.raise_for_status()
        except Exception as e:
            print(f"[arsae] {a}: erro {e}", file=sys.stderr)
            falha = falha or (f"página de {a}: {e}" if a == ano else None)
            continue
        r.encoding = "utf-8"
        pagina = _arsae_parse(r.text)
        if not pagina:
            print(f"[arsae] {a}: página sem nenhuma CP reconhecida — layout mudou?", file=sys.stderr)
            falha = falha or (f"página de {a} sem nenhuma CP reconhecida (layout mudou?)" if a == ano else None)
            continue
        link = ARSAE_PAGE.format(ano=a)
        for num, cp in pagina.items():
            hashes = {_h(h): t for h, t in cp["docs"].items()}
            # "Consulta e Audiência Pública nº 70 – Cofaturamento…" → rótulo + tema
            # (às vezes sem espaço antes do traço: "nº 51– Definição…")
            partes = re.split(r"\s*[–—-]\s+", cp["titulo"], maxsplit=1)
            rotulo, tema = partes[0], (partes[1] if len(partes) > 1 else "")
            if num not in cps:
                if not seed:
                    msgs.append((f"🚰 ARSAE-MG · {rotulo}",
                                 f"{tema}\n{len(hashes)} documento{'s' if len(hashes) != 1 else ''} publicado{'s' if len(hashes) != 1 else ''}",
                                 f"{link}#CP{num}"))
            else:
                novos = [t or "(documento)" for h, t in hashes.items() if h not in set(cps[num])]
                if novos:
                    n = len(novos)
                    lista = "\n".join(f"• {t[:100]}" for t in novos[:6]) + (f"\n…e mais {n - 6}" if n > 6 else "")
                    msgs.append((f"📎 ARSAE-MG · {rotulo} · {n} documento{'s' if n > 1 else ''} novo{'s' if n > 1 else ''}",
                                 f"{tema[:120]}\n{lista}", f"{link}#CP{num}"))
            cps[num] = sorted(set(cps.get(num, [])) | set(hashes))
        if atual:
            mod[str(a)] = atual

    if not dry:
        for title, body, click in msgs[:PUSH_CAP_PER_RUN]:
            notify.send(title, body, click=click, tags=["potable_water"], equipe=True)

    state["arsae"] = {"mod": mod, "cps": cps}
    print(f"[arsae] {len(cps)} CPs no state, {len(msgs)} alertas" + (" (seed silencioso)" if seed else ""))
    if falha:  # o que deu pra ler já foi alertado e guardado acima
        raise FonteFora(falha)
    return len(msgs)


# ============== SEI (processos escolhidos em sei_watch.txt) ==============
# Andamento de tramitação não alerta: é ~90% do histórico (medido em 5 processos
# ANEEL, 07/10/2026). O resto é texto escrito à mão ("PROCESSO DELIBERADO COM A
# PAUTA DA 18ª RPO…", "EM ATENÇÃO PARECER…", "Recurso - 1º LRCAP").
_SEI_ROTINA = re.compile(
    r"^\s*(?:processo\s+(?:recebido|remetido)\b|conclus[ãa]o\s+do\s+processo|reabertura\s+do\s+processo"
    r"|processo\s+[\d./-]+\s+(?:anexado|desanexado)|processo\s+p[úu]blico\s+gerado"
    r"|(?:disponibilizad[oa]|cancelad[oa])\b.*acesso\s+externo)",
    re.IGNORECASE,
)


def alert_sei(state: dict, dry: bool) -> int:
    """Documento novo + andamento fora da rotina, uma mensagem por processo.

    Lê o SEI direto (link público com hash). Se não conseguir (Cloudflare no
    IP do Actions, SEI fora), usa o que o refresh do PC commitou em
    sei_processes.json. State['sei'][id] = {"and": hashes dos andamentos mais
    recentes, "docs": TODOS os protocolos (doc novo pode entrar no meio da
    lista), "rest": protocolos vistos COM CADEADO (restritos)}. Documento de
    "rest" que aparece com link = liberado (a pedido, 23/11/2026: a NT e o AIR
    de uma proposta de CP ficam restritos até a decisão da Diretoria). Processo
    sem state (inclusive recém-adicionado) só semeia."""
    import sei_monitor  # curl_cffi + parser; import tardio: só quem usa paga

    # Do Actions o Cloudflare bloqueia o SEI em todo ciclo (08-19/10/2026): 2
    # tentativas e cai logo pro que o PC commitou, sem gastar ~3min por ciclo.
    tentativas = 2 if os.environ.get("GITHUB_ACTIONS") == "true" else sei_monitor.MAX_RETRIES
    st_all = state.get("sei") if isinstance(state.get("sei"), dict) else {}
    # Lista COMPLETA de documentos (com link e cadeado) que o PC commita: o
    # sei_processes.json só traz os 10 mais recentes.
    historico = sei_monitor.load_historico()
    novo_state, msgs = {}, []
    ao_vivo, idade_pc = 0, []  # idade_pc: horas desde a última leitura do PC (fallback)
    processos = [p for p in sei_monitor.load_processes() if p.get("url") and p.get("ntfy_enabled", True)]
    for i, p in enumerate(processos):
        if i:
            time.sleep(2)  # gentil com o SEI
        try:
            d = sei_monitor.parse_process(p["url"], max_attempts=tentativas)
            if not d["andamentos"] and not d["documentos"]:
                raise ValueError("página sem andamentos nem documentos (bloqueio?)")
            ands, docs = d["andamentos"], d["documentos"]
            and_hashes, protos = [a["hash"] for a in ands], [x["protocolo"] for x in docs]
            numero = d.get("processo") or p.get("processo")
            docs_todos = docs
            ao_vivo += 1
        except Exception as e:
            if "documentos_protocolos" not in p:  # PC ainda não coletou no formato novo
                print(f"[sei] {p.get('label') or p['url'][-12:]}: sem leitura ({e})", file=sys.stderr)
                if p["id"] in st_all:
                    novo_state[p["id"]] = st_all[p["id"]]
                continue
            ands, docs = p.get("last_andamentos_top10") or [], p.get("last_documentos_top10") or []
            and_hashes, protos = p.get("andamentos_seen") or [], p["documentos_protocolos"]
            numero = p.get("processo")
            docs_todos = (historico.get(p["id"]) or {}).get("documentos") or docs
            idade_pc.append(_horas_desde(p.get("last_check_at")))

        prev = st_all.get(p["id"])
        # Cadeado: só conta como restrito o que veio marcado (dado antigo do PC,
        # sem o campo, não entra), e só é "liberado" o que estava em "rest" antes.
        publicos = {x["protocolo"]: x for x in docs_todos if x.get("link")}
        restritos = {x["protocolo"] for x in docs_todos if x.get("restrito") and "/" not in x["protocolo"]}
        rest_antes = set((prev or {}).get("rest", []))
        # Andamentos vêm do mais novo pro mais velho: guarda os 60 mais recentes
        # (união com o anterior, senão um fallback mais velho "esquece" o que já foi avisado).
        novo_state[p["id"]] = {
            "and": list(dict.fromkeys(and_hashes[:60] + (prev or {}).get("and", [])))[:120],
            "docs": sorted(set(protos) | set((prev or {}).get("docs", []))),
            "rest": sorted((rest_antes - set(publicos)) | restritos),
        }
        if prev is None:
            continue  # seed silencioso

        vistos_and, vistos_docs = set(prev.get("and", [])), set(prev.get("docs", []))
        det_and = {a["hash"]: a for a in ands}
        det_doc = {x["protocolo"]: x for x in docs}
        linhas, anexados = [], 0
        liberados = [publicos[pr] for pr in sorted(rest_antes & set(publicos))]
        for x in liberados:  # com o link do documento: é o que se quer abrir
            linhas.append(f"🔓 liberado: {x.get('tipo')} — {x.get('unidade')} ({x.get('data')})\n{x['link']}")
        for proto in protos:
            if proto in vistos_docs:
                continue
            x = det_doc.get(proto)
            if "/" in proto:  # processo anexado (recurso, requerimento…) — vira contagem
                anexados += 1
            elif x:
                linhas.append(f"📄 {x.get('tipo')} — {x.get('unidade')} ({x.get('data')})")
            else:
                linhas.append(f"📄 documento {proto}")
        for h in and_hashes[:30]:
            a = det_and.get(h)
            if h in vistos_and or not a or _SEI_ROTINA.match(a.get("descricao") or ""):
                continue
            linhas.append(f"📝 {(a.get('datahora') or '')[:10]} {a.get('unidade')}: {(a.get('descricao') or '')[:140]}")
        if anexados:
            linhas.append(f"+ {anexados} processo{'s' if anexados > 1 else ''} anexado{'s' if anexados > 1 else ''}")
        if not linhas:
            continue
        corpo = "\n".join(linhas[:8]) + (f"\n…e mais {len(linhas) - 8}" if len(linhas) > 8 else "")
        titulo = p.get("label") or numero or "processo"
        msgs.append((f"{'🔓' if liberados else '📂'} SEI · {titulo}",
                     (f"{numero}\n" if numero and numero not in titulo else "") + corpo, p.get("url")))

    if not dry:
        for title, body, link in msgs[:PUSH_CAP_PER_RUN]:
            notify.send(title, body, click=link, tags=["open_file_folder"], equipe=True)

    state["sei"] = novo_state  # processo tirado da lista sai do state
    pior = max(idade_pc) if idade_pc else None
    fonte = f"{ao_vivo} ao vivo" + (f", {len(idade_pc)} pelo PC (leitura mais velha: {pior:.0f}h)" if idade_pc else "")
    print(f"[sei] {len(processos)} processos ({fonte}), {len(msgs)} alertas")
    # Sem leitura ao vivo e PC parado há mais de 1 dia: o alerta de processo está
    # cego. Vira anotação do Actions, que a API pública mostra (os logs não).
    if idade_pc and not ao_vivo and pior > 24:
        print(f"::warning::SEI sem leitura ao vivo (Cloudflare) e dados do PC de {pior:.0f}h atrás")
    if idade_pc and not ao_vivo and not dry:
        _avisa_sei_parado(state, min(idade_pc))  # a leitura MAIS NOVA: PC parado de vez
    return len(msgs)


def _avisa_sei_parado(state: dict, horas: float) -> None:
    """Telegram quando o PC passa de 24h sem ler NENHUM processo (a pedido,
    19/10/2026): o silêncio deixa de ser ambíguo. Dia útil, a partir das 9h BRT,
    no máximo 1 por dia (state['sei_parado'] = data do último aviso). Nada se
    perde: quando o PC volta, o alert_sei compara com o state e avisa tudo."""
    agora = datetime.now(timezone.utc) - timedelta(hours=3)
    hoje = agora.strftime("%Y-%m-%d")
    if horas <= 24 or agora.weekday() >= 5 or agora.hour < 9 or state.get("sei_parado") == hoje:
        return
    desde = (agora - timedelta(hours=horas)).strftime("%d/%m %H:%M") if horas != float("inf") else "?"
    if notify.send("⚠️ SEI · alertas de processo pausados",
                   f"O SEI da ANEEL bloqueia o GitHub, e o notebook não lê os processos desde {desde}. "
                   "Quando ele voltar a rodar, o que mudou nesse meio-tempo chega de uma vez. "
                   "Entrada em pauta e decisões da Diretoria continuam chegando (pela pauta).",
                   tags=["warning"]):
        state["sei_parado"] = hoje


def _horas_desde(iso) -> float:
    """Horas desde um timestamp ISO; sem fuso = BRT (gravações antigas do PC)."""
    try:
        t = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return float("inf")
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone(timedelta(hours=-3)))
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600


# ============== SEI pela pauta da Diretoria (sem o PC) ==============
# O SEI bloqueia o Actions (Cloudflare): documento e andamento só saem com o PC
# ligado. Os momentos de DECISÃO dos processos do sei_watch.txt saem, sem o PC,
# pela pauta das reuniões da Diretoria (dados abertos da ANEEL, que o Actions lê;
# a pauta sai ~4 dias antes da reunião e o resultado, com o ato gerado, na
# atualização seguinte). Os 5 processos de 10/2026 somam 34 aparições em pauta.
ANEEL_PAUTA_API = ("https://dadosabertos.aneel.gov.br/api/3/action/datastore_search"
                   "?resource_id=43386a8b-4781-44ec-a082-fa7fdfe33186&limit=400&sort=DatReuniao%20desc")
_PROC_NUM = re.compile(r"48500\.?\d{6}/?\d{4}-?\d{2}")


def _proc_chave(num) -> str:
    """Nº do processo → 17 dígitos. Processo migrado do sistema antigo tem 9 na
    frente da sequência no SEI e 0 na pauta (48500.904885/2020-63 = 48500.004885/2020-63)."""
    d = re.sub(r"\D", "", num or "")
    return d[:5] + "0" + d[6:] if len(d) == 17 and d[5] == "9" else d


def _particulas(nome: str) -> str:
    """'GENTIL NOGUEIRA DE SA JUNIOR' → 'Gentil Nogueira de Sa Junior'."""
    return " ".join(w if w in {"de", "da", "do", "dos", "das", "e"} else w.capitalize()
                    for w in (nome or "").lower().split())


def alert_sei_pauta(state: dict, dry: bool) -> int:
    """Processo do sei_watch.txt que entra na pauta de uma reunião da Diretoria
    (de hoje em diante) e o resultado (deliberado, pedido de vista, retirado…,
    com o ato gerado). Nº do processo: o que o PC leu do SEI ou um 48500.… escrito
    no apelido (processo recém-incluído, antes de o PC ler).

    State['sei_pauta'] = {item: "pauta" | "resultado"}; item = reunião + processo
    + começo do assunto (estável entre as atualizações semanais). Sem state, só
    semeia o que já passou; reunião futura já alerta. Só marca depois de enviado."""
    import sei_monitor  # load_processes; import tardio, como no alert_sei

    alvos = {}
    for p in sei_monitor.load_processes():
        num = p.get("processo") or next(iter(_PROC_NUM.findall(p.get("label") or "")), None)
        if p.get("ntfy_enabled", True) and num:
            alvos[_proc_chave(num)] = p
    if not alvos:
        return 0
    try:
        r = requests.get(ANEEL_PAUTA_API, timeout=60)
        r.raise_for_status()
        recs = r.json()["result"]["records"]
    except Exception as e:
        raise FonteFora(f"pauta nos dados abertos da ANEEL: {e}") from e

    hoje = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d")
    seed = not isinstance(state.get("sei_pauta"), dict)
    st = {} if seed else dict(state["sei_pauta"])
    # Processo recém-incluído no sei_watch.txt: o que já aconteceu só semeia,
    # como na 1ª run (a Enel SP tinha 16 itens na pauta: seriam 16 alertas de uma
    # vez). Sem a lista ainda, conta como conhecido quem já tem item no state.
    conhecidos = set(state.get("sei_pauta_procs") or {u.split("|")[1] for u in st if u.count("|") >= 2})
    msgs = []  # (uid, status anterior, título, corpo, link)
    for rec in recs:
        dia = (rec.get("DatReuniao") or "")[:10]
        assunto = " ".join((rec.get("TxtAssunto") or "").split())
        resultado = (rec.get("DscResultadoJulgamento") or "").strip()
        resultado = "" if resultado in ("None", "null") else resultado
        for d in re.findall(r"\d{17}", rec.get("NumProcesso") or ""):
            p = alvos.get(_proc_chave(d))
            if not p:
                continue
            uid = f"{rec.get('IdeReuniao')}|{_proc_chave(d)}|{assunto[:60]}"
            antes = st.get(uid)
            agora = "resultado" if resultado else "pauta"
            if antes == "resultado" or antes == agora:
                continue
            st[uid] = agora
            if (seed or _proc_chave(d) not in conhecidos) and (resultado or dia < hoje):
                continue  # 1ª run ou processo novo: o que já aconteceu só semeia
            if not resultado and dia < hoje:
                continue  # item de reunião que já passou, ainda sem resultado: espera o resultado
            titulo = p.get("label") or p.get("processo") or "processo"
            quando = f"{rec.get('IdeReuniao')} de {dia[8:10]}/{dia[5:7]}"
            if resultado:
                ato = f"{rec.get('NomTipoAtoAdministrativo')} {rec.get('NumAtoAdministrativo')}"
                ato = "" if ato.startswith(("None", "null")) else f" · {ato}"
                decisao = " ".join((rec.get("TxtDecisaoJulgamento") or "").split())
                decisao = "" if decisao in ("None", "null") else decisao
                corpo = (f"{quando}{ato}\n{assunto[:220]}"
                         + (f"\nDecisão: {decisao[:280]}" if decisao else ""))
                msgs.append((uid, antes, f"⚖️ SEI · {titulo}: {resultado}", corpo, p.get("url")))
            else:
                rel = _particulas(rec.get("NomDiretorRelator"))
                corpo = f"{quando}" + (f" · relator(a): {rel}" if rel else "") + f"\n{assunto[:300]}"
                msgs.append((uid, antes, f"🗓️ SEI · {titulo} na pauta de {dia[8:10]}/{dia[5:7]}", corpo, p.get("url")))

    for i, (uid, antes, title, body, link) in enumerate(msgs):
        if i >= PUSH_CAP_PER_RUN or dry or not notify.send(title, body, click=link, tags=["spiral_calendar"], equipe=True):
            if antes is None:
                st.pop(uid, None)  # não saiu (cap, simulação ou falha): tenta no próximo ciclo
            else:
                st[uid] = antes
    state["sei_pauta"] = st
    state["sei_pauta_procs"] = sorted(conhecidos | set(alvos))
    print(f"[sei_pauta] {len(alvos)} processos, {len(recs)} itens de pauta lidos, {len(msgs)} alertas"
          + (" (seed silencioso)" if seed else ""))
    return len(msgs)


# ============== ANEEL CP / Tomada de Subsídios ==============
# Dois caminhos, que compartilham state['aneel_partic']['avisados'] (o mesmo nº
# de CP/TS nunca alerta duas vezes):
#  1. alert_aneel_noticias: as notícias da ANEEL no gov.br, que o Actions LÊ.
#     Não depende do PC e sai 1-2 dias ANTES da listagem oficial.
#  2. alert_aneel_partic: a listagem oficial (Liferay antigo.aneel), que bloqueia
#     o Actions (0 itens em todo run do GitHub); só o PC coleta e commita
#     aneel_aux_history.json. Reforço, e é o que traz o prazo e a prorrogação.
# AP fica de fora (escolha do user).
ANEEL_HISTORY = Path("aneel_aux_history.json")
ANEEL_PARTIC_TIPOS = {"partic_cp": "Consulta Pública", "partic_ts": "Tomada de Subsídios"}
# Link = listagem: o link de detalhe carrega p_auth (token de sessão).
ANEEL_PARTIC_LISTAGEM = {"partic_cp": "https://antigo.aneel.gov.br/consultas-publicas",
                         "partic_ts": "https://antigo.aneel.gov.br/tomadas-de-subsidios"}


def _dmy(s):
    try:
        return datetime.strptime(s or "", "%d/%m/%Y")
    except ValueError:
        return None


def alert_aneel_partic(state: dict, dry: bool) -> int:
    """CP/TS nova (entry com first_seen — só nasce em item inédito — ainda não
    avisada) e prazo prorrogado (só prazo lido na página de detalhe).

    State['aneel_partic'] = {"avisados": [ids], "prazos": {id: prazo avisado}}.
    Sem state, herda o que o alerta antigo (dentro do aneel_aux, até 08/10/2026)
    gravou no próprio histórico: notified_at / notified_deadline."""
    if not ANEEL_HISTORY.exists():
        return 0
    itens = json.loads(ANEEL_HISTORY.read_text(encoding="utf-8")).get("items", {})
    st = state.get("aneel_partic")
    if not isinstance(st, dict):
        st = {"avisados": [k for k, e in itens.items() if e.get("notified_at")],
              "prazos": {k: e["notified_deadline"] for k, e in itens.items() if e.get("notified_deadline")}}
    avisados, prazos = set(st.get("avisados", [])), dict(st.get("prazos", {}))
    # Referência de prazo SÓ da listagem. A listagem e o DOU às vezes divergem em
    # 1 dia (CP 036/2026: DOU 22/11, listagem 23/11), e comparar entre fontes dava
    # falso "prorrogado". `prazos` (compartilhado) segue como o último prazo
    # anunciado: aparece no "antes" e evita repetir prorrogação que o DOU já deu.
    ref = dict(st.get("prazos_listagem", {}))

    def _resumo(e, limit):
        s = (e.get("summary") or e.get("objeto") or "").replace("**", "").strip()
        return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"

    msgs = []
    agora = datetime.now()
    for k, e in itens.items():
        rotulo = ANEEL_PARTIC_TIPOS.get(e.get("type"))
        if not rotulo:
            continue
        num = "/".join(k.rsplit("_", 2)[-2:])  # partic_cp_036_2026 → 036/2026
        fim = e.get("deadline") if e.get("deadline_source") == "detalhe" else None
        link = ANEEL_PARTIC_LISTAGEM[e["type"]]
        if e.get("first_seen") and k not in avisados:
            # Item antigo que REAPARECE na listagem não é "novo" (TS 022/2024, prazo
            # 13/01/2025, recoletada em 05/11/2026, alertou a cada ciclo em 11/11):
            # prazo vencido há mais de 30 dias ou início há mais de 120 → só registra.
            prazo, inicio = _dmy(e.get("deadline")), _dmy(e.get("start_date"))
            if (prazo and prazo < agora - timedelta(days=30)) or (inicio and inicio < agora - timedelta(days=120)):
                avisados.add(k)
                continue
            corpo = _resumo(e, 300) + (f"\nContribuições até {e['deadline']}" if e.get("deadline") else "")
            msgs.append((k, fim, f"🏛️ ANEEL · {rotulo} nº {num}", corpo, link))
            continue
        if not _dmy(fim):
            continue
        if not _dmy(ref.get(k)) or _dmy(fim) < _dmy(ref[k]):
            ref[k] = fim  # 1ª leitura (ou correção pra menos): referência silenciosa
        elif _dmy(fim) > _dmy(ref[k]):
            if _dmy(prazos.get(k)) and _dmy(prazos[k]) >= _dmy(fim):
                ref[k] = fim  # o DOU já anunciou esse prazo (ou um maior): não repete
            else:
                msgs.append((k, fim, f"⏳ ANEEL · {rotulo} nº {num} · prazo prorrogado",
                             f"{_resumo(e, 150)}\nPrazo: {prazos.get(k) or ref[k]} → {fim}", link))

    for k, fim, title, body, link in msgs[:PUSH_CAP_PER_RUN]:
        if not dry and notify.send(title, body, click=link, tags=["classical_building"], equipe=True):
            avisados.add(k)
            if fim:
                prazos[k] = ref[k] = fim  # falha no envio = referência velha, tenta de novo

    # Guarda os avisados de QUALQUER origem: a notícia e o DOU avisam CP que o PC
    # ainda nem coletou. Podar pelo histórico do PC apagava esses avisos e a
    # listagem realertaria quando o PC coletasse (bug de 08/10/2026). Só sai o
    # que é de ano anterior ao passado (o id termina no ano: partic_cp_036_2026)
    # E não está mais na listagem: podar um id que a listagem ainda mostra fazia
    # ele parecer novo no ciclo seguinte (a TS 022/2024 alertou a cada 5 min).
    ano_min = str(datetime.now().year - 1)
    manter = lambda a: a[-4:] >= ano_min or a in itens
    state["aneel_partic"] = {"avisados": sorted(a for a in avisados if manter(a)),
                             "prazos": {k: v for k, v in prazos.items() if manter(k)},
                             "prazos_listagem": {k: v for k, v in ref.items() if manter(k)}}
    print(f"[aneel_partic] {len(msgs)} alertas")
    return len(msgs)


# ---- DOU Seção 3: o aviso OFICIAL de abertura (a garantia) ----
# Toda CP/TS da ANEEL sai como "AVISO DE CONSULTA PÚBLICA Nº 36/2026" / "AVISO DE
# TOMADA DE SUBSÍDIOS Nº 29/2026" na Seção 3, no mesmo dia em que entra no site
# de consultas (medido 10/08-08/10/2026: CPs 27-37 e TSs 20-39, todas lá). O
# in.gov.br recusa robôs desde ~26/11/2026: a Seção 3 vem do INLABS (inlabs.py).
DOU_ATRASO_MAX = 10  # fonte parada: ao voltar, relê até tantos dias
_DOU_NUM = re.compile(r"(consulta\s+p[úu]blica|tomada\s+de\s+subs[íi]dios)\s+n[ºo°.]*\s*(\d{1,3})/(\d{4})", re.IGNORECASE)
_DOU_ABERTURA = re.compile(r"^\s*aviso\s+de\s+(?:consulta\s+p[úu]blica|tomada\s+de\s+subs[íi]dios)\b", re.IGNORECASE)
# "Período para envio: 1º/10/2026 a 30/10/2026" (dia 1 vem com ordinal)
_DOU_PERIODO = re.compile(r"Per[íi]odo[^:]{0,40}:\s*(\d{1,2}º?/\d{1,2}/\d{4})\s*a\s*(\d{1,2}º?/\d{1,2}/\d{4})", re.IGNORECASE)
# "Modalidade:Intercâmbio de documentos." / "Modalidade: Intercâmbio de documentos" (TS 040/2026)
_DOU_MODALIDADE = re.compile(r"\s*Modalidade\s*:\s*Interc[âa]mbio\s+de\s+documentos\.?", re.IGNORECASE)


def _dou_aneel_secao3(dias: list, state: dict, hoje) -> tuple:
    """Atos da ANEEL na Seção 3 (edição normal e extra) dos dias ainda não lidos por
    completo. Retorna (atos, edições lidas agora). Edição 'fim' não é mais baixada: o
    zip da Seção 3 é grande e o cache do Actions dura só um elo."""
    import inlabs

    lidos, sessao = state.get("aneel_dou_dias") or {}, []
    atos, agora_lidas = [], []
    for d in dias:
        for secao in ("DO3", "DO3E"):
            chave = f"{d.isoformat()} {secao}"
            if lidos.get(chave) == "fim":
                continue
            lista = inlabs.edicao(d.isoformat(), secao, sessao)
            if lista is None:
                continue
            # A normal não muda depois de publicada; a extra e o 404 só fecham com o dia encerrado.
            if d < hoje or (secao == "DO3" and lista):
                agora_lidas.append(chave)
            for a in lista:
                if inlabs.fonte(a) == "ANEEL":
                    atos.append({"urlTitle": f"inlabs-{a['id']}", "title": a["titulo"], "artType": a["tipo"],
                                 "content": a["texto"][:3000], "texto": a["texto"], "pubDate": a["data"],
                                 "link": a["link"]})
    return atos, agora_lidas


def alert_aneel_dou(state: dict, dry: bool) -> int:
    """Aviso de abertura de CP/TS e aviso de prorrogação, do DOU (hoje e o dia útil
    anterior, o que cobre fim de semana e loop parado). Abertura de CP/TS já
    avisada pela notícia ou pela listagem não repete, mas o prazo do DOU vira a
    referência pra prorrogação. Várias TS no mesmo dia (lote de DEC/FEC) = 1
    mensagem. State['aneel_dou'] = urlTitles já processados; sem state, semeia.
    Aviso que gera alerta só vira "visto" depois de enviado."""
    hoje = (datetime.now(timezone.utc) - timedelta(hours=3)).date()
    anterior = hoje - timedelta(days={0: 3, 6: 2}.get(hoje.weekday(), 1))  # seg→sex, dom→sex
    # Fonte parada há dias: relê desde que parou, senão as CP/TS do período se perdem.
    parou = ((state.get("saude") or {}).get("ANEEL · DOU Seção 3") or {}).get("desde")
    if parou:
        ini = (datetime.fromisoformat(parou) - timedelta(hours=3)).date() - timedelta(days=1)
        anterior = max(min(anterior, ini), hoje - timedelta(days=DOU_ATRASO_MAX))
    dias = [anterior + timedelta(days=n) for n in range((hoje - anterior).days + 1)]
    try:
        atos, lidas = _dou_aneel_secao3(dias, state, hoje)
    except Exception as e:
        # Sem o dia completo, não marca nada como visto (o state fica intacto).
        raise FonteFora(f"DOU Seção 3 (INLABS): {e}") from e
    seed = not isinstance(state.get("aneel_dou"), list)
    vistos = list(state.get("aneel_dou") or [])
    partic = state.get("aneel_partic") if isinstance(state.get("aneel_partic"), dict) else {"avisados": [], "prazos": {}}
    avisados, prazos = set(partic.get("avisados", [])), dict(partic.get("prazos", {}))
    # Objeto de cada CP/TS do aviso, pra seção "Consultas abertas" do e-mail de PLs
    # (CP que só passou pelo DOU, com o PC desligado, não tinha objeto em lugar
    # nenhum). Fora do aneel_partic: o alert_aneel_partic reescreve aquele dict.
    objetos = dict(state.get("aneel_objetos") or {})

    def visto(uid):
        if uid not in vistos:
            vistos.append(uid)

    novos, prorrogs = [], []
    for a in atos:
        uid = a.get("urlTitle")
        if not uid or uid in vistos:
            continue
        titulo = re.sub(r"<[^>]+>", "", a.get("title") or "").strip()
        m = _DOU_NUM.search(f"{titulo} {re.sub(r'<[^>]+>', ' ', a.get('content') or '')}")
        prorroga = bool(re.search(r"prorroga", f"{a.get('artType')} {titulo}", re.IGNORECASE))
        if seed or not m or not (prorroga or _DOU_ABERTURA.match(titulo)):
            visto(uid)  # retificação, extrato, resultado…
            continue
        tipo = "partic_cp" if m.group(1).lower().startswith("consulta") else "partic_ts"
        link, completo, objeto = a["link"], a["texto"], ""
        mo = re.search(r"Objeto\s*:\s*(.+?)(?:\s*A\s+íntegra|\n\n|$)", completo, re.IGNORECASE | re.DOTALL)
        if mo:
            objeto = " ".join(mo.group(1).split())
        if not objeto:
            # "Objeto obter subsídios…" sem dois-pontos (prorrogação da TS 030/2026): o
            # extrator do dou_mme exige "Objeto:" e a página INTEIRA, com o cabeçalho do
            # DOU ("Publicado em… Edição… Página…"), virava o objeto do alerta.
            mo = re.search(r"\bObjeto\s*:?\s*(.+?)\s*(?:Per[íi]odo|Modalidade|$)", " ".join((completo or "").split()))
            objeto = mo.group(1) if mo else ""
        corpo = " ".join((objeto or completo or "").split())
        p = _DOU_PERIODO.search(corpo) or _DOU_PERIODO.search(completo or "")
        ini, fim = (_dmy(p.group(1).replace("º", "")), _dmy(p.group(2).replace("º", ""))) if p else (None, None)
        item = {"uid": uid, "k": f"{tipo}_{int(m.group(2)):03d}_{m.group(3)}", "tipo": tipo,
                "num": f"{int(m.group(2)):03d}/{m.group(3)}", "pub": a.get("pubDate"), "link": link,
                "inicio": ini.strftime("%d/%m/%Y") if ini else None, "fim": fim.strftime("%d/%m/%Y") if fim else None,
                "objeto": _DOU_MODALIDADE.sub("", _DOU_PERIODO.sub("", corpo)).strip(" .")}
        if item["objeto"]:
            objetos[item["k"]] = item["objeto"][:300]
        if fim and fim.date() < hoje:  # recuperando dias perdidos: prazo já acabou, não há o que avisar
            visto(uid)
            continue
        if prorroga:
            prorrogs.append(item)
        elif item["k"] in avisados:  # notícia/listagem já avisou: só guarda o prazo oficial
            if item["fim"]:
                prazos.setdefault(item["k"], item["fim"])
            visto(uid)
        else:
            novos.append(item)

    msgs = []  # (itens, título, corpo, link)
    for tipo in ("partic_cp", "partic_ts"):
        grupo = sorted((i for i in novos if i["tipo"] == tipo), key=lambda i: i["k"])
        rotulo = ANEEL_PARTIC_TIPOS[tipo]
        if len(grupo) > 3:  # lote (ex.: 15 TS de DEC/FEC no mesmo dia)
            plural = {"partic_cp": "Consultas Públicas", "partic_ts": "Tomadas de Subsídios"}[tipo]
            linhas = "\n".join(f"• nº {i['num']}: {i['objeto'][:90]}" for i in grupo[:5])
            fims = {i["fim"] for i in grupo if i["fim"]}
            nums = ", ".join(i["num"].split("/")[0] for i in grupo)
            msgs.append((grupo, f"🏛️ ANEEL · {len(grupo)} {plural} (DOU)",
                         f"nºs {nums}/{grupo[0]['num'].split('/')[1]}\n{linhas}"
                         + (f"\n…e mais {len(grupo) - 5}" if len(grupo) > 5 else "")
                         + (f"\nContribuições até {next(iter(fims))}" if len(fims) == 1 else ""), grupo[0]["link"]))
        else:
            for i in grupo:
                quando = f"\nContribuições: {i['inicio']} a {i['fim']}" if i["fim"] else ""
                msgs.append(([i], f"🏛️ ANEEL · {rotulo} nº {i['num']}",
                             f"{i['objeto'][:280]}{quando}\n(aviso no DOU de {i['pub']})", i["link"]))
    for i in prorrogs:
        antes = prazos.get(i["k"])
        msgs.append(([i], f"⏳ ANEEL · {ANEEL_PARTIC_TIPOS[i['tipo']]} nº {i['num']} · prazo prorrogado",
                     i["objeto"][:200] + (f"\nPrazo: {antes} → {i['fim']}" if antes and i["fim"] else "")
                     + f"\n(aviso no DOU de {i['pub']})", i["link"]))

    enviados = 0
    for itens, title, body, link in msgs[:PUSH_CAP_PER_RUN]:
        if dry or not notify.send(title, body, click=link, tags=["classical_building"], equipe=True):
            continue  # não marca como visto: tenta no próximo ciclo
        for i in itens:
            visto(i["uid"])
            avisados.add(i["k"])
            if i["fim"]:
                prazos[i["k"]] = i["fim"]
        enviados += 1

    # Edição só fecha se nada dela ficou pendente de envio.
    if not dry and all(a.get("urlTitle") in vistos for a in atos):
        fechadas = {**(state.get("aneel_dou_dias") or {}), **{c: "fim" for c in lidas}}
        state["aneel_dou_dias"] = dict(sorted(fechadas.items())[-40:])
    partic.update(avisados=sorted(avisados), prazos=prazos)
    state["aneel_partic"] = partic
    state["aneel_dou"] = vistos[-500:]
    state["aneel_objetos"] = {k: v for k, v in objetos.items() if k[-4:] >= str(hoje.year - 1)}
    print(f"[aneel_dou] {len(atos)} atos ANEEL na Seção 3, {enviados} alertas" + (" (seed silencioso)" if seed else ""))
    return enviados


# Título fala de CP/TS (e não de audiência) → candidata. Sai a notícia de
# encerramento/resultado ("ANEEL encerra Consulta Pública e aprova regras…").
# Medido em 08/10/2026: 16 títulos de CP/TS (jan-out), 15 aberturas — muitas sem
# verbo de abertura ("Consulta Pública vai tratar…", "Consulta discutirá…").
_NOT_TEMA = re.compile(r"consulta|tomadas?\s+de\s+subs[íi]dios?", re.IGNORECASE)
_NOT_AP = re.compile(r"audi[êe]ncia", re.IGNORECASE)
_NOT_FECHA = re.compile(r"encerr|conclu[íi]|resultado|\bap[óo]s\b", re.IGNORECASE)
_NOT_APROVA = re.compile(r"\baprova", re.IGNORECASE)
_NOT_ABRE = re.compile(r"\babr(?:e|em|iu)\b|abert[ao]s?\b|abertura", re.IGNORECASE)
# "ANEEL aprova Consulta Pública para discutir…" (20/10/2026, a CP 038) é ABERTURA:
# o que se aprova é a própria CP, não regras saídas de uma ("aprova regras após…").
_NOT_APROVA_CP = re.compile(
    r"\baprova\w*\s+(?:a\s+)?(?:abertura\s+de\s+)?(?:nova\s+|uma\s+)?(?:consulta|tomadas?\s+de\s+subs)", re.IGNORECASE)
_NOT_NUM_CP = re.compile(r"(?:Consulta\s+P[úu]blica|\bCP)\s*(?:n[ºo°.]*\s*)?(\d{1,3})/(\d{4})", re.IGNORECASE)
_NOT_NUM_TS = re.compile(r"(?:Tomadas?\s+de\s+Subs[íi]dios?|\bTS)\s*(?:n[ºo°.]*\s*)?(\d{1,3})/(\d{4})", re.IGNORECASE)
ANEEL_NOTICIA_MAX_DIAS = 4  # 1ª run / loop parado: não despeja notícia velha


def alert_aneel_noticias(state: dict, dry: bool) -> int:
    """CP/TS anunciada nas notícias da ANEEL (gov.br). 1 request pela lista e 1
    por notícia candidata ainda não vista. O nº da CP/TS vem do texto ("Consulta
    Pública nº 37/2026", "CP 035/2026") e entra em aneel_partic.avisados, o que
    silencia o alerta da listagem quando o PC coletar a mesma CP depois.

    State['aneel_noticias'] = ids de notícia já processados. Notícia com mais de
    ANEEL_NOTICIA_MAX_DIAS só é marcada como vista."""
    import aneel_aux  # parser da lista + detalhe (trafilatura); import tardio

    lista = aneel_aux.fetch_news_list()
    if not lista:
        raise FonteFora("lista de notícias vazia (gov.br fora ou layout mudou?)")
    vistos = list(state.get("aneel_noticias") or [])
    ja = set(vistos)
    partic = state.get("aneel_partic") if isinstance(state.get("aneel_partic"), dict) else {"avisados": [], "prazos": {}}
    avisados = set(partic.get("avisados", []))
    hoje = (datetime.now(timezone.utc) - timedelta(hours=3)).date()

    msgs = []
    for it in lista:
        if it["id"] in ja:
            continue
        titulo = it["title"].strip()
        fecha = _NOT_FECHA.search(titulo) or (_NOT_APROVA.search(titulo) and not _NOT_ABRE.search(titulo)
                                              and not _NOT_APROVA_CP.search(titulo))
        if not _NOT_TEMA.search(titulo) or _NOT_AP.search(titulo) or fecha:
            vistos.append(it["id"]); ja.add(it["id"])
            continue
        try:
            data, corpo = aneel_aux.fetch_news_detail(it["link"])
        except Exception as e:
            print(f"[aneel_noticias] {it['link'][-50:]}: {e}", file=sys.stderr)
            continue  # tenta de novo no próximo ciclo
        if not corpo:
            continue
        d = _dmy(data)
        # nº/ano da própria CP/TS (o texto às vezes cita CPs antigas: só vale o ano da notícia)
        ids = [f"partic_cp_{int(n):03d}_{a}" for n, a in _NOT_NUM_CP.findall(corpo) if d and int(a) == d.year]
        ids += [f"partic_ts_{int(n):03d}_{a}" for n, a in _NOT_NUM_TS.findall(corpo) if d and int(a) == d.year]
        ids = list(dict.fromkeys(ids))
        velha = not d or (hoje - d.date()).days > ANEEL_NOTICIA_MAX_DIAS
        if velha or (ids and all(i in avisados for i in ids)):  # velha, ou a listagem (PC) já avisou
            vistos.append(it["id"]); ja.add(it["id"])
            continue
        partes = [f"{ANEEL_PARTIC_TIPOS[i.rsplit('_', 2)[0]]} nº {i.rsplit('_', 2)[1]}/{i.rsplit('_', 2)[2]}" for i in ids[:3]]
        rotulo = " + ".join(partes) or ("Consulta Pública" if re.search(r"consulta", titulo, re.I) else "Tomada de Subsídios")
        # trecho logo depois do título no texto da notícia
        resto = corpo[corpo.find(titulo) + len(titulo):] if titulo in corpo else corpo
        resto = re.sub(r"Publicado em \S+ \S+|Atualizado em \S+ \S+", " ", resto)
        resto = " ".join(resto.split())
        trecho = resto if len(resto) <= 240 else resto[:239].rstrip() + "…"
        msgs.append((it["id"], ids, f"🏛️ ANEEL · {rotulo}", f"{titulo}\n{trecho}\n(notícia de {data})", it["link"]))

    # Só vira "vista" depois de enviada: falha no envio = tenta no próximo ciclo.
    for nid, ids, title, body, link in msgs[:PUSH_CAP_PER_RUN]:
        if not dry and notify.send(title, body, click=link, tags=["classical_building"], equipe=True):
            avisados.update(ids)
            vistos.append(nid)

    partic["avisados"] = sorted(avisados)
    state["aneel_partic"] = partic
    state["aneel_noticias"] = vistos[-300:]
    print(f"[aneel_noticias] {len(lista)} notícias, {len(msgs)} alertas")
    return len(msgs)


# ============== TCU (processos do projetos_watch.txt) ==============
# A pedido (10/11/2026), SÓ os processos do TCU no projetos_watch.txt (hoje,
# Angra 3: TC 023.368/2025-0). A consulta processual do TCU bloqueia robôs, então
# os dois sinais vêm dos dados abertos oficiais:
#  1. sessão de julgamento: tcu_pauta.json (tcu-pauta.yml, 3x/dia). O TCU só
#     registra a sessão no dia em que ela acontece (nunca antes).
#  2. acórdão novo: webservice de acórdãos. Ele NÃO traz o nº do processo: o
#     acórdão é reconhecido pelos termos da 4ª coluna do projetos_watch.txt no
#     título/sumário (Acórdão 2908/2026 cita "Angra 3", "Eletronuclear", "ENBPar";
#     nos 900 acórdãos de out-nov/2026 foi o único). Publica com alguns dias de
#     atraso em relação à sessão; consultado de hora em hora.
TCU_PAUTA_FILE = Path("tcu_pauta.json")
# Arquivo anual de acórdãos (dados abertos). A API de acórdãos limita acessos por IP
# e não respondeu ao Actions nenhuma vez entre 13/11 e 29/12/2026.
TCU_ACORDAOS_CSV = ("https://sites.tcu.gov.br/dados-abertos/jurisprudencia/arquivos/"
                    "acordao-completo/acordao-completo-{ano}.csv")
TCU_ACORDAO_LINK = ("https://contas.tcu.gov.br/pesquisaJurisprudencia/#/detalhamento/11/*/KEY:%22{key}%22/"
                    "DTRELEVANCIA%2520desc%252C%2520NUMACORDAOINT%2520desc/false/1/false")
TCU_LINK = ("https://pesquisa.apps.tcu.gov.br/documento/processo/*/NUMEROSOMENTENUMEROS%253A{}/"
            "DTAUTUACAOORDENACAO%2520desc%252C%2520NUMEROCOMZEROS%2520desc/0")


def _sem_acento(s: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFD", s or "").encode("ascii", "ignore").decode().lower()


def _tcu_watch() -> list:
    """[{tc, apelido, termos, link}] das linhas 'TCU | nº | apelido | termo; termo'."""
    try:
        linhas = Path("projetos_watch.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for linha in linhas:
        partes = [x.strip() for x in linha.split("|")]
        if linha.lstrip().startswith("#") or len(partes) < 2 or partes[0].upper() != "TCU":
            continue
        d = re.sub(r"\D", "", partes[1])
        if len(d) != 11:
            continue
        termos = [_sem_acento(t).strip() for t in (partes[3] if len(partes) > 3 else "").split(";") if t.strip()]
        out.append({"tc": f"{d[:3]}.{d[3:6]}/{d[6:10]}-{d[10]}", "apelido": partes[2] if len(partes) > 2 and partes[2] else f"TC {partes[1]}",
                    "termos": termos, "link": TCU_LINK.format(int(d))})
    return out


def _tcu_acordaos(ano: int, desde: str, mod_lido: str) -> tuple:
    """(acórdãos do ano com sessão a partir de `desde`, Last-Modified do arquivo).
    O arquivo tem ~400MB, do acórdão mais novo para o mais antigo: lê em fluxo e para
    na data de corte (~60MB, 10s). Lista vazia se o arquivo não mudou desde a última
    leitura, ou se o do ano ainda não existe (janeiro)."""
    import csv

    csv.field_size_limit(10 ** 8)  # relatório e voto vêm inteiros na linha
    url, cab = TCU_ACORDAOS_CSV.format(ano=ano), {"User-Agent": "Mozilla/5.0"}
    r = requests.head(url, timeout=30, headers=cab, allow_redirects=True)
    if r.status_code == 404 and not mod_lido and datetime.now(timezone.utc).month <= 2:
        return [], None
    r.raise_for_status()
    mod = r.headers.get("Last-Modified") or ""
    if mod and mod == mod_lido:
        return [], mod
    out = []
    with requests.get(url, timeout=60, headers=cab, stream=True) as r:
        r.raise_for_status()
        linhas = csv.reader((l.decode("utf-8", "replace") + "\n" for l in r.iter_lines(chunk_size=1 << 18)), delimiter="|")
        campos = next(linhas, [])
        if not {"KEY", "PROC", "TITULO", "SUMARIO", "DATASESSAO"} <= set(campos):
            raise FonteFora(f"acórdãos do TCU {ano}: arquivo sem as colunas esperadas")
        for linha in linhas:
            a = dict(zip(campos, linha))
            d = a.get("DATASESSAO") or ""
            if f"{d[6:10]}-{d[3:5]}-{d[:2]}" < desde:
                break
            out.append({k: a.get(k) or "" for k in ("KEY", "PROC", "TITULO", "SUMARIO", "DATASESSAO", "NUMACORDAO",
                                                    "ANOACORDAO", "COLEGIADO", "RELATOR")})
    if not out and not mod_lido:
        raise FonteFora(f"acórdãos do TCU {ano}: arquivo sem acórdão desde {desde}")
    return out, mod


def alert_tcu(state: dict, dry: bool) -> int:
    """Sessão de julgamento e acórdão novo dos processos TCU acompanhados.

    State['tcu'] = {"sessoes": [tc|data|colegiado], "acordaos": {key: info do
    acórdão reconhecido (o Monitor Regulatório mostra)}, "acordaos_em": ISO da
    última consulta, "acordaos_mod": {ano: data do arquivo já lido}}. Sem state, só semeia (nada do que já existe alerta)."""
    watch = _tcu_watch()
    if not watch:
        return 0
    seed = not isinstance(state.get("tcu"), dict)
    st = {} if seed else dict(state["tcu"])
    sessoes = list(st.get("sessoes", []))
    acordaos = dict(st.get("acordaos", {}))
    msgs, falha = [], None

    pauta = _load_json(str(TCU_PAUTA_FILE), {})
    for w in watch:
        for s in (pauta.get("processos") or {}).get(w["tc"], []):
            uid = f"{w['tc']}|{s['data']}|{s.get('colegiado')}"
            if uid in sessoes:
                continue
            sessoes.append(uid)
            if seed:
                continue
            dia = f"{s['data'][8:10]}/{s['data'][5:7]}/{s['data'][:4]}"
            msgs.append((f"⚖️ TCU · {w['apelido']}",
                         f"Sessão de julgamento no {s.get('colegiado') or 'TCU'} em {dia}\n"
                         f"TC {w['tc']}" + (f" · relator(a): {s['relator']}" if s.get("relator") else "")
                         + "\nO acórdão aparece nos dados abertos do TCU algumas semanas depois.", w["link"]))

    # Acórdãos: olha de hora em hora se o arquivo do ano mudou (o TCU atualiza de
    # tempos em tempos, não todo dia). Ficam em semente até a 1ª leitura que DER
    # CERTO: acórdão antigo não pode virar alerta na leitura seguinte.
    seed_ac = seed or not st.get("acordaos_em")
    if seed_ac or _horas_desde(st.get("acordaos_em")) >= 0.95:
        agora = datetime.now(timezone.utc)
        mods, lista, erro = dict(st.get("acordaos_mod") or {}), [], None
        # Folga de 60 dias: o acórdão entra no arquivo semanas depois da sessão (o de
        # 25/12/2026 ia até 02/12). O que já foi reconhecido está em "acordaos" e não
        # repete. Na troca da API pelo arquivo, 21 dias: antes disso a API já tinha lido.
        lido = st.get("acordaos_lido")
        base = datetime.fromisoformat(lido or st.get("acordaos_em") or agora.isoformat())
        desde = (base - timedelta(days=60 if lido else 21)).strftime("%Y-%m-%d")
        try:
            for ano in [agora.year] + ([agora.year - 1] if agora.month <= 2 else []):
                achados, mod = _tcu_acordaos(ano, desde, mods.get(str(ano)))
                lista += achados
                if mod:
                    mods[str(ano)] = mod
        except Exception as e:
            erro = e
        if erro is None:
            st["acordaos_em"] = agora.isoformat(timespec="seconds")
            if lista:
                st["acordaos_lido"] = st["acordaos_em"]
            st["acordaos_mod"] = mods
            st.pop("acordaos_falha_desde", None)
        else:
            st.setdefault("acordaos_falha_desde", agora.isoformat(timespec="seconds"))
            falha, lista = f"acórdãos do TCU: {erro}", []
        for a in lista:
            key = a["KEY"]
            if not key or key in acordaos:
                continue
            texto = _sem_acento(f"{a['TITULO']} {a['SUMARIO']}")
            w = next((w for w in watch if w["tc"] in a["PROC"]), None) or \
                next((w for w in watch if any(t in texto for t in w["termos"])), None)
            if not w:
                continue
            info = {"tc": w["tc"], "titulo": a["TITULO"], "numero": a["NUMACORDAO"], "ano": a["ANOACORDAO"],
                    "colegiado": a["COLEGIADO"], "data": a["DATASESSAO"], "relator": a["RELATOR"].title(),
                    "sumario": a["SUMARIO"][:700], "url": TCU_ACORDAO_LINK.format(key=key),
                    "visto_em": agora.isoformat(timespec="seconds")}
            acordaos[key] = info
            if seed_ac:
                continue
            msgs.append((f"⚖️ TCU · {w['apelido']}: Acórdão {info['numero']}/{info['ano']} ({info['colegiado']})",
                         f"Sessão de {info['data']} · relator(a): {info['relator']}\n{info['sumario'][:450]}", info["url"]))

    if not dry:
        for title, body, link in msgs[:PUSH_CAP_PER_RUN]:
            notify.send(title, body, click=link, tags=["scales"], equipe=True)
    st.update(sessoes=sessoes[-300:], acordaos=acordaos)
    state["tcu"] = st
    print(f"[tcu] {len(watch)} processos, {len(sessoes)} sessões vistas, {len(acordaos)} acórdãos reconhecidos, "
          f"{len(msgs)} alertas" + (" (seed silencioso)" if seed else ""))
    if falha:  # sessão (acima) já foi tratada e guardada
        raise FonteFora(falha)
    return len(msgs)


# ============== PROGRAMAS (projetos_watch.txt: PROGRAMA | termos | …) ==============
# A pedido (11/11/2026): UniversalizaSP, os novos blocos de saneamento em SP. A
# página oficial (Secretaria de Parcerias, SPI) tem Incapsula e bloqueia robôs;
# as notícias oficiais da Agência SP e da SEMIL têm a API do WordPress aberta.
# Busca de hora em hora pelos termos; entra a notícia com o nome do programa no
# título/resumo ou citado 2+ vezes no texto (só "universalização" ou 1 menção de
# passagem = ruído, medido em 11/11/2026). Agenda do dia da SEMIL fica de fora.
PROGRAMA_FONTES = {"Agência SP": "https://www.agenciasp.sp.gov.br/wp-json/wp/v2/posts",
                   "SEMIL": "https://semil.sp.gov.br/wp-json/wp/v2/posts"}
_AGENDA_DIA = re.compile(r"^(segunda|ter[çc]a|quarta|quinta|sexta)-feira|^s[áa]bado|^domingo", re.IGNORECASE)


def _txt_html(s: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def programas_watch() -> list:
    """[{slug, termos, regex, apelido, link, resumo}] das linhas
    'PROGRAMA | termo; termo | apelido | link oficial | resumo'."""
    try:
        linhas = Path("projetos_watch.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for linha in linhas:
        partes = [x.strip() for x in linha.split("|")]
        if linha.lstrip().startswith("#") or len(partes) < 3 or partes[0].upper() != "PROGRAMA":
            continue
        termos = [t.strip() for t in partes[1].split(";") if t.strip()]
        if not termos:
            continue
        # "Universaliza SP" casa UniversalizaSP, Universaliza SP e Universaliza-SP.
        rx = re.compile("|".join(r"\b" + r"[\s-]*".join(map(re.escape, _sem_acento(t).split())) + r"\b" for t in termos))
        out.append({"slug": re.sub(r"[^a-z0-9]+", "-", _sem_acento(partes[2]).split(":")[0]).strip("-"),
                    "termos": termos, "regex": rx, "apelido": partes[2],
                    "link": partes[3] if len(partes) > 3 else "", "resumo": partes[4] if len(partes) > 4 else ""})
    return out


def _chave_titulo(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _sem_acento(t))[:70].strip()


def alert_programas(state: dict, dry: bool) -> int:
    """Notícia oficial nova (Agência SP / SEMIL) dos programas do projetos_watch.txt.
    State['programas'][slug] = {"itens": [notícias, a mais nova primeiro],
    "vistos": [chaves], "lido_em"}; o Monitor Regulatório lê os itens daqui.
    Mesma notícia nas duas fontes = 1 item (chave = título normalizado)."""
    progs = programas_watch()
    if not progs:
        return 0
    todos = state.setdefault("programas", {})
    msgs, falhas = [], []
    for pg in progs:
        st = todos.get(pg["slug"])
        seed = not isinstance(st, dict)
        st = {} if seed else dict(st)
        if not seed and _horas_desde(st.get("lido_em")) < 0.95:
            continue  # de hora em hora
        achados, ok = {}, 0
        for fonte, api in PROGRAMA_FONTES.items():
            try:
                for termo in pg["termos"]:
                    r = requests.get(api, params={"search": termo, "per_page": 20, "_fields": "date,link,title,excerpt,content"},
                                     timeout=60, headers={"User-Agent": "Mozilla/5.0"})
                    r.raise_for_status()
                    for p in r.json():
                        titulo = _txt_html(p["title"]["rendered"])
                        resumo = _txt_html(p["excerpt"]["rendered"])
                        n = len(pg["regex"].findall(_sem_acento(_txt_html(p["content"]["rendered"]))))
                        if _AGENDA_DIA.match(titulo) or not (pg["regex"].search(_sem_acento(f"{titulo} {resumo}")) or n >= 2):
                            continue
                        k = _chave_titulo(titulo)
                        it = achados.setdefault(k, {"chave": k, "titulo": titulo, "data": p["date"][:10],
                                                    "resumo": resumo[:400], "links": []})
                        if not any(l["url"] == p["link"] for l in it["links"]):
                            it["links"].append({"fonte": fonte, "url": p["link"]})
                        it["data"] = min(it["data"], p["date"][:10])
                ok += 1
            except Exception as e:
                falhas.append(f"{fonte}: {e}")
        if not ok:
            continue  # as duas fontes fora: tenta no próximo ciclo
        anteriores = {i["chave"]: i for i in st.get("itens", [])}
        vistos = set(st.get("vistos", []))
        for k, it in achados.items():
            if k in anteriores:  # junta fontes novas da mesma notícia
                for l in it["links"]:
                    if not any(x["url"] == l["url"] for x in anteriores[k]["links"]):
                        anteriores[k]["links"].append(l)
            else:
                anteriores[k] = it
            if k in vistos:
                continue
            vistos.add(k)
            if not seed:
                msgs.append((f"🏗️ {pg['apelido']}", f"{it['titulo']}\n{' e '.join(l['fonte'] for l in it['links'])} · "
                             f"{it['data'][8:10]}/{it['data'][5:7]}", it["links"][0]["url"]))
        itens = sorted(anteriores.values(), key=lambda i: i["data"], reverse=True)[:80]
        todos[pg["slug"]] = {"itens": itens, "vistos": sorted(vistos)[-500:],
                             "lido_em": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "apelido": pg["apelido"]}
        print(f"[programas] {pg['slug']}: {len(achados)} notícias lidas, {len(itens)} guardadas"
              + (" (seed silencioso)" if seed else ""))
    if not dry:
        for title, body, link in msgs[:PUSH_CAP_PER_RUN]:
            notify.send(title, body, click=link, tags=["building_construction"], equipe=True)
    if falhas and len(falhas) >= len(PROGRAMA_FONTES):
        raise FonteFora("; ".join(falhas)[:200])
    return len(msgs)


# ============== MAIN ==============
# Consultas públicas / tomadas de subsídios, na ordem em que rodam. ANEEL:
# listagem (PC) → DOU → notícia — se duas virem a mesma CP no ciclo, sai a
# versão com prazo. Todas a pedido (07-08/10/2026); só a listagem depende do PC.
CONSULTAS = [
    ("MME · consultas públicas", alert_mme_cp),
    ("ANP · consultas (biometano)", alert_anp_cp),  # lê de 15 em 15 min (14/12/2026)
    ("ARSESP", alert_arsesp),
    ("ARSAE-MG", alert_arsae),
    ("ANEEL · listagem do PC", alert_aneel_partic),
    ("ANEEL · DOU Seção 3", alert_aneel_dou),
    ("ANEEL · notícias", alert_aneel_noticias),
]
FONTE_CEGA_HORAS = 12


def _fonte(state: dict, nome: str, fn) -> int:
    """Roda um alerta. Erro numa fonte não derruba as outras nem o save_state
    (senão realerta). FonteFora/erro fica em state['saude'][nome] — só fonte COM
    falha, pra não gerar commit a cada ciclo — e vira anotação do Actions."""
    saude = state.setdefault("saude", {})
    try:
        n = fn(state, dry=False)
    except Exception as e:
        print(f"[{nome}] falhou: {e}", file=sys.stderr)
        print(f"::warning::{nome}: {str(e)[:180]}")
        saude.setdefault(nome, {"desde": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "erro": str(e)[:200]})
        return 0
    saude.pop(nome, None)
    return n


def _avisa_fontes_cegas(state: dict) -> None:
    """Telegram quando uma fonte passa de FONTE_CEGA_HORAS sem responder (a pedido,
    21/10/2026): em 20-21/10 o gov.br mudou o layout e o alerta pelas notícias da
    ANEEL ficou mudo sem ninguém saber. Mesma regra do aviso do SEI: dia útil, a
    partir das 9h BRT, no máximo 1 por dia por fonte."""
    agora = datetime.now(timezone.utc) - timedelta(hours=3)
    hoje = agora.strftime("%Y-%m-%d")
    if agora.weekday() >= 5 or agora.hour < 9:
        return
    cegas = [(n, s) for n, s in (state.get("saude") or {}).items()
             if s.get("avisado") != hoje and _horas_desde(s.get("desde")) > FONTE_CEGA_HORAS]
    if not cegas:
        return
    linhas = [f"• {n}: sem leitura desde {agora - timedelta(hours=_horas_desde(s['desde'])):%d/%m %H:%M} "
              f"({(s.get('erro') or '')[:90]})" for n, s in cegas]
    if notify.send("⚠️ Alertas · fonte de consulta sem leitura",
                   "\n".join(linhas) + "\nEnquanto isso, CP/TS dessa fonte podem passar sem alerta.",
                   tags=["warning"]):
        for _, s in cegas:
            s["avisado"] = hoje


def main():
    # --consultas: só CP/TS (o loop do Actions roda assim a cada 5min; o ciclo
    # completo, com Top do Dia e SEI, a cada 15min).
    so_consultas = "--consultas" in sys.argv[1:]
    # notify usa NTFY_TOPIC do ambiente; espelha o da config se houver.
    if CONFIG.get("ntfy_topic"):
        os.environ.setdefault("NTFY_TOPIC", CONFIG["ntfy_topic"])

    state = load_state()
    total = 0
    if not so_consultas:
        # A pedido do usuário (11/06/2026): SÓ notificar Top do Dia com nota >=60.
        # Notícias por keyword (alert_news) e DOU (alert_dou) foram DESLIGADAS — as
        # funções seguem definidas (fácil reativar), mas não são chamadas. FR/
        # Comunicado continuam vindo do cvm_realtime/cvm_fast.
        news_items = collect_news()  # fetch uma vez (usado pelo score)
        total += alert_news_score(news_items, state, dry=False)
    for nome, fn in CONSULTAS:
        total += _fonte(state, nome, fn)
    if not so_consultas:
        # Processos SEI escolhidos em sei_watch.txt (a pedido, 07/10/2026). try: um
        # erro aqui não pode impedir o save_state (senão realerta).
        try:
            total += alert_sei(state, dry=False)
        except Exception as e:
            print(f"[sei] falhou: {e}", file=sys.stderr)
        # Os mesmos processos pela pauta da Diretoria, sem o PC (a pedido, 21/10/2026).
        total += _fonte(state, "ANEEL · pauta (processos SEI)", alert_sei_pauta)
        # Processos do TCU do projetos_watch.txt (Angra 3; a pedido, 10/11/2026).
        total += _fonte(state, "TCU · sessões e acórdãos", alert_tcu)
        # Programas (UniversalizaSP): notícias oficiais da Agência SP e da SEMIL.
        total += _fonte(state, "Programas · notícias oficiais SP", alert_programas)
    try:
        _avisa_fontes_cegas(state)
    except Exception as e:
        print(f"[saude] aviso falhou: {e}", file=sys.stderr)
    save_state(state)
    print(f"Total: {total} push notifications enviados")


if __name__ == "__main__":
    main()
