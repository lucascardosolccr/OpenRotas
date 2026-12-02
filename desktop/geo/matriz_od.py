# -*- coding: utf-8 -*-
"""OpenRotas Desktop — MATRIZ ORIGEM↔DESTINO (§29): distâncias entre vários centros.

Dado um conjunto de locais (Cidade/UF ou lon,lat), monta a MATRIZ NxN de distâncias entre todos
os pares — base para planejar alocação entre múltiplos centros ("qual par é o mais distante?",
"quão perto estão entre si?").

Distância por padrão ESTIMADA (modo 'estimado'): linha reta (haversine, offline) corrigida pelo fator
de sinuosidade do web (geo.distancia) — PARIDADE com a aplicação web, que nunca reporta a reta crua.
Com motor OSRM local/externo (--osrm) refina para distância RODOVIÁRIA real via /table, FATIADO em blocos
e paralelo (respeita o teto de coords do OSRM — matrizes grandes não falham nem caem no geodésico;
melhor-esforço). `--geodesico` força a linha reta pura (modo 'geodesico'). Entrega
dict + texto + HTML (heatmap da matriz + KPIs) + Excel. Puro/defensivo (numpy + stdlib): nunca levanta."""
from __future__ import annotations

import sys
import html
import logging
from pathlib import Path

_AQUI = Path(__file__).resolve().parent
for _p in (_AQUI, _AQUI.parent, _AQUI.parent / "app", _AQUI.parent / "data_local"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

logger = logging.getLogger("openrotas.desktop.geo.matriz")


def _reg():
    import desktop_config as cfg
    import local_data
    return local_data.LocalDataRegistry(cfg.app_root(), cfg.user_data_dir() / "data_local")


def _suspeita_coord(lon, lat):
    """Motivos de suspeita (troca lat/lon, fora do Brasil, (0,0)) para uma coordenada CRUA do usuário —
    via geo.distancia (paridade com _validar_centroide_br do web). [] quando plausível. Nunca levanta."""
    try:
        from geo import distancia
        return distancia.validar_coordenada_br(lon, lat)
    except Exception:
        return []


def _resolver_ponto(tok, reg):
    """'lon,lat' | 'Cidade/UF' | (lon,lat) → {ok,lon,lat,nome,uf[,coord_suspeita]}."""
    try:
        if isinstance(tok, (tuple, list)) and len(tok) >= 2:
            lo, la = float(tok[0]), float(tok[1])
            return {"ok": True, "lon": lo, "lat": la, "nome": "(%.3f,%.3f)" % (lo, la), "uf": "",
                    "coord_suspeita": _suspeita_coord(lo, la)}
        s = str(tok or "").strip()
        if "," in s and "/" not in s:
            try:
                a, b = s.split(",", 1)
                lo, la = float(a), float(b)
                return {"ok": True, "lon": lo, "lat": la, "nome": "(%.3f,%.3f)" % (lo, la), "uf": "",
                        "coord_suspeita": _suspeita_coord(lo, la)}
            except Exception:
                pass
        from geo import dossie_rota
        r = dossie_rota.resolver_local(s, reg=reg)
        if r.get("ok"):
            # HONESTIDADE: homônimos (mesmo nome em várias UFs) sem UF informada → resolver_local
            # escolhe o 1º e marca ambiguo. Propagamos o aviso para o relatório não computar uma
            # matriz inteira para a cidade errada em silêncio; o usuário vê e pode especificar a UF.
            amb = bool(r.get("ambiguo"))
            ufs_alt = sorted({c.get("uf") for c in r.get("candidatos", []) if c.get("uf")}) if amb else []
            gc = r.get("geocodigo", "")
            fluv = False
            try:
                from geo import distancia
                fluv = distancia.municipio_acesso_fluvial(gc)
            except Exception:
                fluv = False
            return {"ok": True, "lon": r["lon"], "lat": r["lat"],
                    "nome": r.get("nome", s), "uf": r.get("uf", ""), "geocodigo": gc,
                    "ambiguo": amb, "ufs_alt": ufs_alt, "acesso_fluvial": fluv}
        return {"ok": False, "consulta": s, "detalhe": r.get("detalhe", "não resolvido")}
    except Exception:
        return {"ok": False, "consulta": str(tok), "detalhe": "erro"}


import threading as _threading

# OSRM /table limita o nº de coordenadas por chamada (max-table-size, ~100 por padrão) e a URL tem
# limite de tamanho — então matrizes grandes DEVEM ser fatiadas em blocos, senão a chamada falha e TODA
# a matriz cai no geodésico. _MAX_COORDS é o teto PADRÃO de coords por chamada (src+dst); _OSRM_WORKERS
# paraleliza os blocos (o motor LOCAL aguenta concorrência — extrai desempenho sem estourar o público).
_MAX_COORDS = 90
_OSRM_WORKERS = 6

# [TETO AUTOCONFIGURÁVEL] Servidores OSRM podem ter max-table-size menor (ou maior) que o padrão. Em vez
# de chutar, APRENDEMOS o teto real: quando o /table responde TooBig, extraímos o limite da mensagem (ou
# reduzimos pela metade) e cacheamos por URL; o fatiador re-fatia com o teto aprendido. OSRM_MAX_TABLE no
# ambiente sobrepõe. _OSRM_MAX_APRENDIDO: url_norm -> teto aprendido.
_OSRM_MAX_APRENDIDO = {}
_OSRM_MAX_LOCK = _threading.Lock()

# [CACHE DE BLOCOS] Estudos repetidos usam as MESMAS sedes (coords fixas) — então memorizamos cada bloco
# /table bem-sucedido por (url, coords arredondadas src, coords arredondadas dst). Entre estudos (e entre
# candidatos que compartilham destinos), reaproveita sem re-consultar o OSRM. Só sucessos são cacheados
# (falha de rede/TooBig nunca). Limitado para não crescer sem fim. limpar_cache_osrm() zera tudo.
# [PERSISTÊNCIA] O cache (+ tetos aprendidos) é gravado em disco (user_data/cache/osrm_table_cache.json),
# então o 1º estudo após reabrir o app já aproveita o que foi roteado antes. Carrega sob demanda, grava
# com debounce + no fim do processo (atexit). OPENROTAS_SEM_CACHE_DISCO=1 desliga a gravação (testes).
_OSRM_BLOCO_CACHE = {}
_OSRM_BLOCO_CACHE_MAX = 4000
_OSRM_BLOCO_LOCK = _threading.Lock()
_CACHE_DISCO_CARREGADO = False
_CACHE_SUJO = 0                       # blocos novos desde o último salvamento
_CACHE_DISCO_MIN_SALVAR = 16         # só grava disco após acumular esse tanto (evita I/O por bloco)
_CACHE_DISCO_ULT_SALVO = 0.0


def _url_norm(url) -> str:
    return (url or "").rstrip("/")


def _cache_disco_path():
    """Caminho do cache /table em disco (persistente entre sessões). None se indisponível."""
    try:
        import desktop_config as _dc
        p = _dc.user_data_dir() / "cache" / "osrm_table_cache.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:
        return None


def _carregar_cache_disco():
    """Carrega (uma vez) o cache de blocos e os tetos aprendidos do disco para a memória. Defensivo."""
    global _CACHE_DISCO_CARREGADO
    if _CACHE_DISCO_CARREGADO:
        return
    _CACHE_DISCO_CARREGADO = True
    try:
        import json
        p = _cache_disco_path()
        if not p or not p.exists():
            return
        d = json.loads(p.read_text(encoding="utf-8"))
        if int(d.get("v", 0)) != 1:
            return
        with _OSRM_MAX_LOCK:
            for u, t in (d.get("tetos") or {}).items():
                try:
                    _OSRM_MAX_APRENDIDO[u] = int(t)
                except Exception:
                    pass
        with _OSRM_BLOCO_LOCK:
            for e in (d.get("entradas") or []):
                try:
                    u = e["u"]
                    s = tuple((round(float(a), 5), round(float(b), 5)) for a, b in e["s"])
                    ds = tuple((round(float(a), 5), round(float(b), 5)) for a, b in e["d"])
                    m = [[(float(v) if v is not None else None) for v in row] for row in e["m"]]
                    _OSRM_BLOCO_CACHE[(u, s, ds)] = m
                    if len(_OSRM_BLOCO_CACHE) >= _OSRM_BLOCO_CACHE_MAX:
                        break
                except Exception:
                    continue
    except Exception:
        logger.info("[MATRIZ] cache /table em disco ilegível; ignorando.", exc_info=True)


def salvar_cache_osrm(force=False):
    """Grava o cache de blocos + tetos aprendidos no disco (escrita atômica). Debounced: só grava se há
    novidade suficiente e passou tempo bastante, salvo force=True. OPENROTAS_SEM_CACHE_DISCO desliga.
    Nunca levanta."""
    global _CACHE_SUJO, _CACHE_DISCO_ULT_SALVO
    try:
        import os as _os
        if _os.environ.get("OPENROTAS_SEM_CACHE_DISCO"):
            return
        import time as _time
        if not force:
            if _CACHE_SUJO < _CACHE_DISCO_MIN_SALVAR or (_time.time() - _CACHE_DISCO_ULT_SALVO) < 20:
                return
        p = _cache_disco_path()
        if not p:
            return
        import json
        with _OSRM_BLOCO_LOCK:
            itens = list(_OSRM_BLOCO_CACHE.items())[-_OSRM_BLOCO_CACHE_MAX:]
        with _OSRM_MAX_LOCK:
            tetos = dict(_OSRM_MAX_APRENDIDO)
        entradas = [{"u": u, "s": [list(x) for x in s], "d": [list(x) for x in ds], "m": m}
                    for (u, s, ds), m in itens]
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"v": 1, "tetos": tetos, "entradas": entradas}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(p)                                 # troca atômica
        _CACHE_SUJO = 0
        _CACHE_DISCO_ULT_SALVO = _time.time()
    except Exception:
        logger.info("[MATRIZ] não consegui salvar o cache /table em disco.", exc_info=True)


def estatisticas_cache() -> dict:
    """Diagnóstico (p/ --status-roteamento): {blocos, tetos:{url:teto}, arquivo}. Carrega o disco antes."""
    _carregar_cache_disco()
    with _OSRM_BLOCO_LOCK:
        n = len(_OSRM_BLOCO_CACHE)
    with _OSRM_MAX_LOCK:
        tetos = dict(_OSRM_MAX_APRENDIDO)
    p = _cache_disco_path()
    return {"blocos": n, "tetos": tetos, "arquivo": str(p) if p else None}


def limpar_cache_osrm():
    """Zera o cache de blocos /table e os tetos aprendidos (memória E disco). Útil se o grafo OSRM for
    reconstruído na mesma sessão (processo longo do desktop) — evita servir distância de um grafo antigo."""
    global _CACHE_SUJO
    with _OSRM_BLOCO_LOCK:
        _OSRM_BLOCO_CACHE.clear()
    with _OSRM_MAX_LOCK:
        _OSRM_MAX_APRENDIDO.clear()
    _CACHE_SUJO = 0
    try:
        p = _cache_disco_path()
        if p and p.exists():
            p.unlink()
    except Exception:
        pass


import atexit as _atexit
_atexit.register(lambda: salvar_cache_osrm(force=True))


def _max_coords_efetivo(url, pedido=None) -> int:
    """Teto de coords por chamada para esta URL: o valor APRENDIDO (de um TooBig anterior), senão
    OSRM_MAX_TABLE do ambiente, senão o `pedido`/padrão. Nunca abaixo de 4."""
    import os as _os
    pedido = int(pedido or _MAX_COORDS)
    u = _url_norm(url)
    with _OSRM_MAX_LOCK:
        apr = _OSRM_MAX_APRENDIDO.get(u)
    if apr:
        return max(4, min(pedido, int(apr)))
    env = _os.environ.get("OSRM_MAX_TABLE")
    if env:
        try:
            return max(4, min(pedido, int(float(env))))
        except Exception:
            pass
    return max(4, pedido)


def _registrar_toobig(url, limite=None) -> int:
    """Aprende um teto menor para esta URL após um TooBig. Com `limite` (extraído da mensagem do OSRM)
    usa-o; sem número confiável, reduz pela metade a partir do teto atual. Só diminui, nunca aumenta."""
    u = _url_norm(url)
    with _OSRM_MAX_LOCK:
        atual = _OSRM_MAX_APRENDIDO.get(u)
        if limite and int(limite) >= 4:
            novo = int(limite)
        else:
            novo = max(4, (atual or _MAX_COORDS) // 2)
        if atual is None or novo < atual:
            _OSRM_MAX_APRENDIDO[u] = novo
        return _OSRM_MAX_APRENDIDO[u]


def _osrm_table_bloco(pts_src, pts_dst, url, timeout=25):
    """Submatriz RODOVIÁRIA (km) src×dst via OSRM /table com sources/destinations (uma chamada). Cada
    célula é km ou None (par sem rota). None (a submatriz toda) em falha. Em TooBig, aprende o teto real
    do servidor (_registrar_toobig) e devolve None. pts_* = [(lon,lat),...]. Nunca levanta."""
    try:
        import json
        import re
        import urllib.request
        import urllib.error
        allpts = list(pts_src) + list(pts_dst)
        ns, nd = len(pts_src), len(pts_dst)
        if ns == 0 or nd == 0:
            return None
        # Arredonda p/ 5 casas (~1 m): encurta a URL E casa EXATAMENTE com a chave de cache (que também
        # arredonda a 5), então o que é roteado e o que é memorizado são o mesmo ponto.
        coords = ";".join("%.5f,%.5f" % (float(lo), float(la)) for lo, la in allpts)
        src_idx = ";".join(str(i) for i in range(ns))
        dst_idx = ";".join(str(ns + j) for j in range(nd))
        full = ("%s/table/v1/driving/%s?annotations=distance&sources=%s&destinations=%s"
                % (_url_norm(url), coords, src_idx, dst_idx))
        corpo = None
        for _att in range(2):                                # 1 retry em falha TRANSITÓRIA de rede
            try:
                req = urllib.request.Request(full, headers={"User-Agent": "OpenRotas-Desktop"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    corpo = r.read().decode("utf-8", "replace")
                break
            except urllib.error.HTTPError as he:             # OSRM manda 400 em TooBig — não adianta repetir
                corpo = ""
                try:
                    corpo = he.read().decode("utf-8", "replace")
                except Exception:
                    corpo = ""
                if "toobig" in corpo.lower() or he.code == 400:
                    m = re.search(r"maximum[^0-9]*(\d+)", corpo, re.I) or re.search(r"(\d{2,})", corpo)
                    _registrar_toobig(url, int(m.group(1)) if m else None)
                return None
            except Exception:                                # reset/timeout sob carga (local): tenta +1x
                if _att == 0:
                    continue
                raise
        d = json.loads(corpo)
        if str(d.get("code")) != "Ok" or not d.get("distances"):
            if "toobig" in corpo.lower():                    # alguns servidores respondem 200+code
                m = re.search(r"maximum[^0-9]*(\d+)", corpo, re.I) or re.search(r"(\d{2,})", corpo)
                _registrar_toobig(url, int(m.group(1)) if m else None)
            return None
        return [[(v / 1000.0 if v is not None else None) for v in linha] for linha in d["distances"]]
    except Exception:
        logger.info("[MATRIZ] OSRM /table (bloco) indisponível.", exc_info=True)
        return None


def _chave_bloco(pts_src, pts_dst, url):
    """Chave de cache de um bloco: URL + coords arredondadas (~1 m). Sedes repetidas → mesma chave."""
    def _r(p):
        return (round(float(p[0]), 5), round(float(p[1]), 5))
    return (_url_norm(url), tuple(_r(p) for p in pts_src), tuple(_r(p) for p in pts_dst))


def _bloco_cacheado(pts_src, pts_dst, url, timeout=25):
    """_osrm_table_bloco com cache por coords. Reaproveita blocos já roteados (entre estudos / entre
    candidatos com destinos em comum). Só cacheia sucesso. Cópia defensiva na entrada e na saída."""
    global _CACHE_SUJO
    _carregar_cache_disco()                            # traz o cache do disco na 1ª vez
    chave = None
    try:
        chave = _chave_bloco(pts_src, pts_dst, url)
        with _OSRM_BLOCO_LOCK:
            hit = _OSRM_BLOCO_CACHE.get(chave)
        if hit is not None:
            return [list(r) for r in hit]
    except Exception:
        chave = None
    sub = _osrm_table_bloco(pts_src, pts_dst, url, timeout)
    if sub is not None and chave is not None:
        try:
            with _OSRM_BLOCO_LOCK:
                if len(_OSRM_BLOCO_CACHE) >= _OSRM_BLOCO_CACHE_MAX:
                    _OSRM_BLOCO_CACHE.pop(next(iter(_OSRM_BLOCO_CACHE)))   # FIFO aproximado
                _OSRM_BLOCO_CACHE[chave] = [list(r) for r in sub]
                _CACHE_SUJO += 1
        except Exception:
            pass
    return sub


def _fatiar_uma_vez(src_pts, dst_pts, url, timeout, max_coords, progresso=None):
    """Uma passada: fatia src×dst em blocos ≤ max_coords e roda (paralelo). Reassembla preservando None
    por célula. None só em falha TOTAL. Usa o cache de blocos. `progresso(feitos, total)` é chamado a
    cada bloco concluído (thread-safe) — alimenta a barra de progresso da UI."""
    ns, nd = len(src_pts), len(dst_pts)
    b = max(1, int(max_coords) // 2)                 # ≤ b src + ≤ b dst por chamada
    blocos = [(i0, j0) for i0 in range(0, ns, b) for j0 in range(0, nd, b)]
    total = len(blocos)
    out = [[None] * nd for _ in range(ns)]
    algum = False
    _trava = _threading.Lock()
    _feitos = [0]

    def _rodar(ij):
        i0, j0 = ij
        r = _bloco_cacheado(src_pts[i0:i0 + b], dst_pts[j0:j0 + b], url, timeout)
        if progresso is not None:
            try:
                with _trava:
                    _feitos[0] += 1
                    f = _feitos[0]
                progresso(f, total)
            except Exception:
                pass
        return ij, r
    try:
        if total == 1:
            resultados = [_rodar(blocos[0])]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(_OSRM_WORKERS, total)) as ex:
                resultados = list(ex.map(_rodar, blocos))
    except Exception:
        resultados = [_rodar(ij) for ij in blocos]   # fallback serial se o pool falhar
    for (i0, j0), sub in resultados:
        if sub is None:
            continue
        algum = True
        for ii in range(len(sub)):
            _lin = sub[ii]
            for jj in range(len(_lin)):
                out[i0 + ii][j0 + jj] = _lin[jj]
    return out if algum else None


def _osrm_table_fatiado(src_pts, dst_pts, url, timeout=25, max_coords=_MAX_COORDS, progresso=None):
    """Matriz RODOVIÁRIA src×dst (km) via OSRM /table, FATIADA em blocos e paralelizada, com teto
    AUTOCONFIGURÁVEL: se o servidor responder TooBig, aprende o teto real e re-fatia com ele. Reassembla
    preservando None por célula (par sem rota). None só em falha TOTAL (rede). `progresso(feitos, total)`
    acompanha os blocos. Respeita OPENROTAS_NO_NET. Nunca levanta. É o que permite usar o OSRM real em
    estudos GRANDES, em vez de cair no geodésico."""
    import os as _os
    if _os.environ.get("OPENROTAS_NO_NET") or not url:
        return None
    ns, nd = len(src_pts), len(dst_pts)
    if ns == 0 or nd == 0:
        return None
    res = None
    for _tent in range(5):
        mc = _max_coords_efetivo(url, max_coords)
        res = _fatiar_uma_vez(src_pts, dst_pts, url, timeout, mc, progresso)
        if _max_coords_efetivo(url, max_coords) < mc:
            continue                                 # TooBig aprendido → re-fatia com teto menor
        break                                        # matriz (ok/parcial) ou None (falha de rede)
    else:
        res = _fatiar_uma_vez(src_pts, dst_pts, url, timeout,
                              _max_coords_efetivo(url, max_coords), progresso)
    salvar_cache_osrm()                              # persiste o que foi roteado (debounced)
    return res


def _matriz_osrm(lons, lats, url, timeout=25, progresso=None):
    """Matriz RODOVIÁRIA NxN completa (km) via OSRM /table, fatiada/paralela/cacheada quando há muitos
    pontos. None em falha total; None por célula sem rota. Respeita OPENROTAS_NO_NET. Nunca levanta."""
    pts = list(zip(lons, lats))
    return _osrm_table_fatiado(pts, pts, url, timeout=timeout, progresso=progresso)


def calcular(locais, usar_osrm=None, osrm_url=None, reg=None, estimar: bool = True,
             progresso=None) -> dict:
    """Matriz NxN de distâncias entre `locais` (lista ou 'A;B;C'). Devolve {ok, pontos, matriz,
    modo, resumo:{par_distante, par_proximo, media_km, diametro_km}, nota}. Nunca levanta.

    `usar_osrm` (padrão None = AUTO): usa o roteamento OSRM LOCAL se ele estiver no ar — distância
    RODOVIÁRIA real, melhor que a estimativa. True força o OSRM configurado; False nunca usa.
    `estimar` (padrão True): sem OSRM, estima a distância rodoviária pela linha reta × fator de sinuosidade
    do web (modo 'estimado'), em vez da reta crua. `estimar=False` mantém a linha reta pura ('geodesico')."""
    base = {"ok": False, "pontos": [], "matriz": [], "modo": "geodesico", "resumo": {}, "nota": ""}
    try:
        import numpy as np
        reg = reg or _reg()
        if isinstance(locais, str):
            locais = [x for x in locais.split(";") if x.strip()]
        locais = list(locais or [])
        resol = [_resolver_ponto(t, reg) for t in locais]
        pts = [r for r in resol if r.get("ok")]
        if len(pts) < 2:
            base["detalhe"] = "informe ao menos 2 locais resolvíveis"
            base["resolucoes"] = resol
            return base
        lons = [p["lon"] for p in pts]
        lats = [p["lat"] for p in pts]
        n = len(pts)
        from geo import isocronas
        lon_a = np.array(lons, dtype="float64")
        lat_a = np.array(lats, dtype="float64")
        M = [[0.0] * n for _ in range(n)]
        for i in range(n):
            row = isocronas._haversine_km(lons[i], lats[i], lon_a, lat_a)
            for j in range(n):
                M[i][j] = float(round(row[j], 1))
        modo = "geodesico"
        osrm_ok = False
        from geo import dossie_rota as _dr
        from geo import distancia
        fluv = [bool(p.get("acesso_fluvial")) for p in pts]
        _use_osrm, _url_osrm = _dr.resolver_osrm(usar_osrm, osrm_url)
        osrm_fill = [[False] * n for _ in range(n)]
        if _use_osrm:
            rod = _matriz_osrm(lons, lats, _url_osrm, progresso=progresso)
            if rod is not None:
                for i in range(n):
                    for j in range(n):
                        v = rod[i][j] if i < len(rod) and j < len(rod[i]) else None
                        if v is not None:
                            M[i][j] = float(round(v, 1))
                            osrm_fill[i][j] = True
                modo = "rodoviario"
                osrm_ok = True
        if osrm_ok and estimar:
            # Células que o OSRM NÃO roteou (sem estrada: ilha/fluvial → /table devolve null) ficavam com a
            # LINHA RETA crua. Agora caem na ESTIMATIVA (fluvial-aware), não na reta — honesto p/ a Amazônia.
            caiu = False
            for i in range(n):
                for j in range(n):
                    if i != j and not osrm_fill[i][j]:
                        M[i][j] = float(round(distancia.estimar_rodoviaria_km(M[i][j], fluvial=(fluv[i] or fluv[j])), 1))
                        caiu = True
            if caiu:
                modo = "rodoviario-parcial"
        elif estimar and not osrm_ok:
            # Sem OSRM: a matriz vira ESTIMATIVA rodoviária (linha reta × fator de sinuosidade), como o
            # web — nunca a reta crua. CONSCIÊNCIA FLUVIAL: um par com algum extremo de acesso só fluvial
            # (sem estrada) usa o fator FLUVIAL (~3×), não o rodoviário — a estrada não existe ali.
            for i in range(n):
                for j in range(n):
                    if i != j:
                        _flv = fluv[i] or fluv[j]
                        M[i][j] = float(round(distancia.estimar_rodoviaria_km(M[i][j], fluvial=_flv), 1))
            modo = "estimado"
        # Resumo (pares i<j).
        maxv = (-1.0, None); minv = (1e18, None); soma = 0.0; cnt = 0
        for i in range(n):
            for j in range(i + 1, n):
                v = M[i][j]
                soma += v; cnt += 1
                if v > maxv[0]:
                    maxv = (v, (i, j))
                if v < minv[0]:
                    minv = (v, (i, j))
        from geo import distancia
        def _par(pr):
            if not pr[1]:
                return None
            i, j = pr[1]
            # tempo estimado só quando a distância é rodoviária/estimada (não da reta pura). Velocidade
            # FLUVIAL quando algum extremo é de acesso só fluvial (o trecho é por rio, mais lento).
            _flv = bool(pts[i].get("acesso_fluvial") or pts[j].get("acesso_fluvial"))
            _mn = distancia.estimar_tempo_min(pr[0], fluvial=_flv) if modo != "geodesico" else None
            return {"de": pts[i]["nome"], "para": pts[j]["nome"], "km": round(pr[0], 1), "min": _mn}
        base.update({
            "ok": True,
            "pontos": [{"nome": p["nome"], "uf": p.get("uf", ""), "lon": p["lon"], "lat": p["lat"],
                        "ambiguo": bool(p.get("ambiguo")), "ufs_alt": p.get("ufs_alt", []),
                        "coord_suspeita": p.get("coord_suspeita", []),
                        "acesso_fluvial": bool(p.get("acesso_fluvial"))} for p in pts],
            "matriz": M, "modo": modo,
            "resumo": {"n": n, "par_distante": _par(maxv), "par_proximo": _par(minv),
                       "media_km": round(soma / cnt, 1) if cnt else 0.0,
                       "diametro_km": round(maxv[0], 1) if maxv[1] else 0.0,
                       "ambiguos": sum(1 for p in pts if p.get("ambiguo")),
                       "coord_suspeitas": sum(1 for p in pts if p.get("coord_suspeita")),
                       "acesso_fluvial": sum(1 for p in pts if p.get("acesso_fluvial"))},
            "nota": ("Distância %s entre %d pontos." % (distancia.descricao_modo(modo), n)),
        })
        # Roteiro de visita sugerido (milk-run) sobre a MESMA matriz — útil quando os pontos são
        # paradas de um trajeto. Heurística de apoio; não decide a rota.
        if n >= 2:
            base["sequencia"] = sequenciar(M, retornar_origem=False)
        if len(pts) < len(resol):
            base["nao_resolvidos"] = [r.get("consulta") for r in resol if not r.get("ok")]
        return base
    except Exception:
        logger.warning("[MATRIZ] cálculo falhou.", exc_info=True)
        return base


def _osrm_url():
    try:
        from geo import dossie_rota
        return dossie_rota._osrm_url()
    except Exception:
        return None


def _rotulo(p) -> str:
    return "%s%s" % (p["nome"], ("/" + p["uf"]) if p.get("uf") else "")


def _modo_rotulo(modo) -> str:
    """Rótulo curto do modo da matriz ('rodoviário' | 'estimado' | 'geodésico'), via geo.distancia."""
    try:
        from geo import distancia
        return distancia.rotulo_modo(modo)
    except Exception:
        return str(modo)


def sequenciar(matriz, retornar_origem=False) -> dict:
    """Ordem de visita (quase) ótima para N paradas (milk-run) a partir de uma MATRIZ de distâncias
    NxN — a MESMA que calcular() produz, logo RODOVIÁRIA real quando o OSRM local está no ar (melhor
    que o web, que sequencia só sobre a linha reta). Vizinho-mais-próximo a partir do ponto 0 +
    melhoria 2-opt. PURO e defensivo. Retorna {ordem:[idx], distancia_total_km, distancia_por_perna}.
    `retornar_origem=True` fecha o ciclo (volta ao ponto inicial)."""
    vazio = {"ordem": [], "distancia_total_km": 0.0, "distancia_por_perna": []}
    try:
        M = [[float(x) for x in linha] for linha in (matriz or [])]
    except (TypeError, ValueError):
        return dict(vazio)
    n = len(M)
    if n == 0:
        return dict(vazio)
    if n == 1:
        return {"ordem": [0], "distancia_total_km": 0.0, "distancia_por_perna": []}
    if any(len(linha) != n for linha in M):          # matriz não-quadrada → não arrisca
        return {"ordem": list(range(n)), "distancia_total_km": 0.0, "distancia_por_perna": []}

    def _total(seq):
        t = sum(M[seq[i]][seq[i + 1]] for i in range(len(seq) - 1))
        if retornar_origem and len(seq) > 1:
            t += M[seq[-1]][seq[0]]
        return t
    # construção gulosa: vizinho mais próximo a partir de 0
    visit = [False] * n
    ordem = [0]
    visit[0] = True
    for _ in range(n - 1):
        u = ordem[-1]
        nxt, best = -1, float("inf")
        for v in range(n):
            if not visit[v] and M[u][v] < best:
                best, nxt = M[u][v], v
        ordem.append(nxt)
        visit[nxt] = True
    # melhoria 2-opt (reversão de segmentos) — mesmo esquema do web
    it, melhorou = 0, True
    while melhorou and it < 80:
        melhorou = False
        it += 1
        base_t = _total(ordem)
        for i in range(1, n - 1):
            for k in range(i + 1, n):
                nova = ordem[:i] + ordem[i:k + 1][::-1] + ordem[k + 1:]
                nv = _total(nova)
                if nv < base_t - 1e-9:
                    ordem, base_t, melhorou = nova, nv, True
    pernas = [round(float(M[ordem[i]][ordem[i + 1]]), 1) for i in range(n - 1)]
    if retornar_origem and n > 1:
        pernas.append(round(float(M[ordem[-1]][ordem[0]]), 1))
    return {"ordem": ordem, "distancia_total_km": round(sum(pernas), 1), "distancia_por_perna": pernas}


def render_texto(r: dict) -> str:
    if not r.get("ok"):
        return "Matriz O↔D indisponível: %s" % r.get("detalhe", "erro")
    pts = r["pontos"]; M = r["matriz"]
    L = ["MATRIZ ORIGEM↔DESTINO — OpenRotas", "=" * 60,
         "modo: %s · %d pontos" % (_modo_rotulo(r["modo"]), len(pts)), ""]
    for i, p in enumerate(pts):
        marca = "  ⚠ ambígua (há homônimas em %s)" % ", ".join(p.get("ufs_alt", [])) if p.get("ambiguo") else ""
        L.append("%2d. %s%s" % (i + 1, _rotulo(p), marca))
    L.append("")
    if r.get("resumo", {}).get("ambiguos"):
        L.append("⚠ %d cidade(s) ambígua(s): resolvida(s) pela 1ª homônima — especifique a UF "
                 "(ex.: \"Cidade/UF\") para fixar a correta." % r["resumo"]["ambiguos"])
        L.append("")
    nr = r.get("nao_resolvidos") or []
    if nr:
        L.append("⚠ %d local(is) não resolvido(s) e FORA da matriz: %s" % (len(nr), ", ".join(str(x) for x in nr)))
        L.append("")
    susp = [(p, p.get("coord_suspeita")) for p in pts if p.get("coord_suspeita")]
    if susp:
        L.append("⚠ %d coordenada(s) suspeita(s) (verifique a ordem lon,lat e se está no Brasil):" % len(susp))
        for p, mot in susp:
            L.append("    %s — %s" % (_rotulo(p), "; ".join(mot)))
        L.append("")
    flv = [p for p in pts if p.get("acesso_fluvial")]
    if flv:
        from geo import distancia
        L.append("🛶 " + distancia.aviso_fluvial(len(flv)) + " Município(s): "
                 + ", ".join(_rotulo(p) for p in flv))
        L.append("")
    cab = "      " + "".join("%8d" % (j + 1) for j in range(len(pts)))
    L.append(cab)
    for i in range(len(pts)):
        L.append("%4d  " % (i + 1) + "".join("%8.0f" % M[i][j] for j in range(len(pts))))
    rs = r["resumo"]
    L.append("")
    if rs.get("par_distante"):
        from geo import distancia
        pd = rs["par_distante"]; pp = rs["par_proximo"]
        _dur = distancia.formatar_duracao(pd.get("min"))
        L.append("mais distante: %s ↔ %s (%.0f km%s) · mais próximo: %s ↔ %s (%.0f km) · média %.0f km"
                 % (pd["de"], pd["para"], pd["km"], (" ≈ " + _dur) if _dur else "",
                    pp["de"], pp["para"], pp["km"], rs["media_km"]))
    seq = r.get("sequencia")
    if seq and len(seq.get("ordem", [])) >= 2:
        nomes = " → ".join(_rotulo(pts[o]) for o in seq["ordem"])
        L.append("")
        L.append("Roteiro sugerido (vizinho + 2-opt, %s): %s" % (_modo_rotulo(r["modo"]), nomes))
        L.append("  distância total do roteiro: %.0f km" % seq.get("distancia_total_km", 0.0))
    L.append(r["nota"] + " (valores em km)")
    return "\n".join(L)


def _heatmap(r: dict) -> str:
    pts = r["pontos"]; M = r["matriz"]
    n = len(pts)
    mx = 1.0
    for i in range(n):
        for j in range(n):
            if i != j:
                mx = max(mx, M[i][j])
    out = ["<table><thead><tr><th>#</th>"]
    for j in range(n):
        out.append("<th class='num'>%d</th>" % (j + 1))
    out.append("</tr></thead><tbody>")
    for i in range(n):
        out.append("<tr><td title=\"%s\">%d. %s</td>" % (html.escape(_rotulo(pts[i])), i + 1,
                                                         html.escape(_rotulo(pts[i])[:18])))
        for j in range(n):
            v = M[i][j]
            if i == j:
                out.append("<td class='num' style='color:var(--muted)'>—</td>")
            else:
                alpha = 0.06 + 0.82 * (v / mx) if mx else 0.0
                out.append("<td class='num' style='background:rgba(59,130,246,%.2f)' "
                           "data-ork-tip=\"%s → %s: %.0f km\">%.0f</td>"
                           % (alpha, html.escape(_rotulo(pts[i])), html.escape(_rotulo(pts[j])), v, v))
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def construir_html(r: dict) -> str:
    try:
        from resources import tema
    except Exception:
        try:
            import tema
        except Exception:
            tema = None
    if not r.get("ok"):
        if tema is None:
            return "<!doctype html><html><head><meta charset='utf-8'></head><body><pre>%s</pre></body></html>" % html.escape(render_texto(r))
        return tema.documento("Matriz Origem↔Destino", "", "<p class='empty'>%s</p>" % html.escape(render_texto(r)))
    rs = r["resumo"]
    corpo = ["<section class='card'><h2>Resumo</h2><div class='kpis'>",
             "<div class='kpi'><div class='v'>%d</div><div class='l'>Pontos</div></div>" % rs.get("n", 0),
             "<div class='kpi'><div class='v'>%.0f km</div><div class='l'>Par mais distante</div></div>" % rs.get("diametro_km", 0),
             "<div class='kpi'><div class='v'>%.0f km</div><div class='l'>Distância média</div></div>" % rs.get("media_km", 0),
             "<div class='kpi'><div class='v'>%s</div><div class='l'>Modo</div></div>" % html.escape(_modo_rotulo(r["modo"])),
             "</div>"]
    if rs.get("par_distante"):
        from geo import distancia
        pd = rs["par_distante"]; pp = rs["par_proximo"]
        _dur = distancia.formatar_duracao(pd.get("min"))
        corpo.append("<p class='sub' style='margin:10px 2px 0'>Mais distante: <b>%s ↔ %s</b> (%.0f km%s) · "
                     "mais próximo: <b>%s ↔ %s</b> (%.0f km).</p>"
                     % (html.escape(pd["de"]), html.escape(pd["para"]), pd["km"],
                        (" ≈ " + html.escape(_dur)) if _dur else "",
                        html.escape(pp["de"]), html.escape(pp["para"]), pp["km"]))
    ambs = [p for p in r["pontos"] if p.get("ambiguo")]
    if ambs:
        itens = "; ".join("<b>%s</b> (também em %s)" % (html.escape(_rotulo(p)),
                          html.escape(", ".join(p.get("ufs_alt", []))) or "outras UFs") for p in ambs)
        corpo.append("<p class='sub' style='margin:10px 2px 0;color:var(--warn,#b45309)'>"
                     "⚠ %d cidade(s) ambígua(s), resolvida(s) pela 1ª homônima: %s. "
                     "Especifique a UF (ex.: \"Cidade/UF\") para fixar a correta.</p>"
                     % (len(ambs), itens))
    nr = r.get("nao_resolvidos") or []
    if nr:
        corpo.append("<p class='sub' style='margin:10px 2px 0;color:var(--warn,#b45309)'>"
                     "⚠ %d local(is) não resolvido(s) e fora da matriz: %s.</p>"
                     % (len(nr), html.escape(", ".join(str(x) for x in nr))))
    susp = [p for p in r["pontos"] if p.get("coord_suspeita")]
    if susp:
        itens = "; ".join("<b>%s</b> (%s)" % (html.escape(_rotulo(p)),
                          html.escape("; ".join(p.get("coord_suspeita", [])))) for p in susp)
        corpo.append("<p class='sub' style='margin:10px 2px 0;color:var(--warn,#b45309)'>"
                     "⚠ %d coordenada(s) suspeita(s) — verifique a ordem <b>lon,lat</b> e se está no "
                     "Brasil: %s.</p>" % (len(susp), itens))
    flv = [p for p in r["pontos"] if p.get("acesso_fluvial")]
    if flv:
        from geo import distancia
        corpo.append("<p class='sub' style='margin:10px 2px 0;color:var(--warn,#b45309)'>🛶 %s "
                     "Município(s): %s.</p>"
                     % (html.escape(distancia.aviso_fluvial(len(flv))),
                        html.escape(", ".join(_rotulo(p) for p in flv))))
    corpo.append("</section>")
    # Roteiro sugerido (milk-run): ordem de visita de menor distância sobre a matriz.
    seq = r.get("sequencia")
    if seq and len(seq.get("ordem", [])) >= 2:
        nomes = " → ".join("<b>%s</b>" % html.escape(_rotulo(r["pontos"][o])) for o in seq["ordem"])
        corpo.append("<section class='card'><h2>Roteiro sugerido (milk-run)</h2>"
                     "<p>Ordem de visita de menor distância (vizinho-mais-próximo + 2-opt) sobre a "
                     "matriz %s: %s.</p>"
                     "<p class='sub' style='margin:8px 2px 0'>Distância total do roteiro: "
                     "<b>%.0f km</b>. Heurística de apoio ao planejamento — não substitui a decisão "
                     "de rota.</p></section>"
                     % (html.escape(_modo_rotulo(r["modo"])), nomes, seq.get("distancia_total_km", 0.0)))
    if tema is not None:
        # Mapa: os pontos como corredor/waypoints sobre o Brasil.
        try:
            from audit import coverage_auditor as ca
            lons, lats, _u = ca.pontos_municipios()
            rota = [(p["lon"], p["lat"]) for p in r["pontos"]]
            m = tema.mapa_dispersao(lons, lats, rota=rota, titulo="PONTOS DA MATRIZ NO BRASIL") if lons else ""
            if m:
                corpo.append("<section class='card'><h2>Pontos no mapa</h2>%s</section>" % m)
        except Exception:
            pass
    corpo.append("<section class='card'><h2>Matriz de distâncias (km)</h2>%s"
                 "<p class='empty' style='margin:8px 2px 0'>Quanto mais azul, maior a distância. "
                 "Passe o mouse para ver o par. %s</p></section>" % (_heatmap(r), html.escape(r["nota"])))
    if tema is None:
        return "<!doctype html><html><head><meta charset='utf-8'><title>Matriz O↔D — OpenRotas</title></head><body><pre>%s</pre></body></html>" % html.escape(render_texto(r))
    legenda = " · ".join("%d. %s" % (i + 1, _rotulo(p)) for i, p in enumerate(r["pontos"]))
    return tema.documento("Matriz Origem↔Destino", r["nota"], "".join(corpo),
                          "Pontos: " + legenda)


def exportar_excel(r: dict, caminho) -> str | None:
    try:
        if not r.get("ok"):
            return None
        import pandas as pd
        rot = [_rotulo(p) for p in r["pontos"]]
        df = pd.DataFrame(r["matriz"], index=rot, columns=rot)
        pth = Path(caminho)
        pth.parent.mkdir(parents=True, exist_ok=True)
        with pd.ExcelWriter(str(pth), engine="openpyxl") as xw:
            df.to_excel(xw, sheet_name="Matriz_km")
            # Roteiro sugerido (milk-run) numa aba própria: ordem de visita + km por perna.
            seq = r.get("sequencia")
            if seq and len(seq.get("ordem", [])) >= 2:
                ordem = seq["ordem"]
                pernas = seq.get("distancia_por_perna", [])
                rows = []
                for pos, idx in enumerate(ordem):
                    km = pernas[pos - 1] if 0 < pos <= len(pernas) else None
                    rows.append({"ordem": pos + 1, "parada": rot[idx], "km_desde_a_anterior": km})
                pd.DataFrame(rows).to_excel(xw, sheet_name="Roteiro", index=False)
        return str(pth)
    except Exception:
        logger.warning("[MATRIZ] falha ao exportar Excel.", exc_info=True)
        return None


def gerar(caminho, r: dict) -> str | None:
    try:
        p = Path(caminho)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(construir_html(r), encoding="utf-8")
        return str(p)
    except Exception:
        logger.warning("[MATRIZ] falha ao gerar HTML.", exc_info=True)
        return None


def _cli(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    # padrão AUTO (None): usa o OSRM local se estiver no ar. --osrm força; --geodesico = reta pura.
    geod = "--geodesico" in argv
    usar_osrm = False if geod else (True if "--osrm" in argv else None)
    estimar = not geod
    locais = None
    for a in argv:
        if a.startswith("--"):
            continue
        if ";" in a:
            locais = a
            break
    if not locais:
        print('uso: --matriz "Cidade/UF;Cidade/UF;..." [--osrm] [--geodesico] [--html] [--excel]')
        return 2
    r = calcular(locais, usar_osrm=usar_osrm, estimar=estimar)
    print(render_texto(r))
    if r.get("ok") and ("--html" in argv or "--excel" in argv):
        try:
            import desktop_config as cfg
            exp = cfg.ensure_user_dirs()["exports"]
        except Exception:
            exp = Path(".")
        if "--html" in argv:
            got = gerar(exp / "matriz_od.html", r)
            if got:
                print("\nHTML: %s" % got)
                try:
                    import webbrowser
                    webbrowser.open(Path(got).as_uri())
                except Exception:
                    pass
        if "--excel" in argv:
            print("Excel: %s" % (exportar_excel(r, exp / "matriz_od.xlsx") or "falha"))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
