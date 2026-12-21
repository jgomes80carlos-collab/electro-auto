#!/usr/bin/env python3
r"""
Electroverse - carregadores em Portugal e Espanha: precos por kWh e atualizacao do site.

Faz tudo num comando:
  1. le o mapa publico de electroverse.com (sem login) e consulta o preco de cada posto;
     vai gravando o progresso: se parar, corra de novo no mesmo dia e retoma onde ficou;
  2. grava dois CSV (todos os postos / so os abaixo do limite), com a coluna "pais";
  3. atualiza site\index.html (o mapa), marca o que mudou desde a ultima vez e
     guarda uma copia da versao anterior;
  4. com --publicar, corre o wrangler pages deploy (Cloudflare Pages, pasta cf).

Uso (na pasta C:\electro):
  python atualizar_pt_es.py                  recolhe PT+ES e atualiza o site
  python atualizar_pt_es.py --publicar       ... e publica no Cloudflare
  python atualizar_pt_es.py --paises PRT     so Portugal (mais rapido)
  python atualizar_pt_es.py --so-estado --publicar
                                             so atualiza livre/fora de servico (minutos)
  python atualizar_pt_es.py --csv electroverse_pt_es_todos_2026-12-14.csv --publicar
                                             nao recolhe: usa um CSV ja feito
So precisa de Python 3.8+. Opcional: python -m pip install curl_cffi (se o site der 403).
"""
import argparse, csv, http.cookiejar, json, math, os, random, struct, sys, threading, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "https://electroverse.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# Cabecalhos de um Chrome normal no Windows (sem eles o site responde 403 Forbidden).
HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
    "Origin": BASE,
    "Referer": BASE + "/map",
    "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}
BOXES = [  # norte, oeste, sul, este
    (42.2, -9.6, 36.8, -6.1),    # continente
    (33.2, -17.4, 32.3, -16.2),  # Madeira
    (39.8, -31.4, 36.8, -24.9),  # Acores
]
QUERY = """query loc($pk: String!) { chargingLocation(pk: $pk) {
 chargingLocationPk name address city postalCode country maxConnectorSpeed isEjnLocation coordinates
 operator { name }
 indicativePrice { isComplexTariff maxIndicativePrice minIndicativePrice currency { minorUnitConversion } discount { name rate } }
 evses { edges { node { physicalReference status connectors { edges { node { isChargingFree kilowatts speed standard { name }
  priceComponents { __typename
   ... on ConsumptionRate { unitAmount perUnit currencyDetails { minorUnitConversion } }
   ... on TimeRate { unitAmount perUnit currencyDetails { minorUnitConversion } }
   ... on ParkingTimeRate { unitAmount perUnit currencyDetails { minorUnitConversion } }
   ... on ConnectionFee { unitAmount currencyDetails { minorUnitConversion } } } } } } } } } } }"""


# Se existir a biblioteca opcional curl_cffi (pip install curl_cffi), os pedidos imitam
# um Chrome a nivel de TLS, o que passa protecoes anti-bot que bloqueiam o Python normal.
try:
    from curl_cffi import requests as _cffi
except Exception:
    _cffi = None

_local = threading.local()
_cookies = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_cookies))
_warm_lock = threading.Lock()
_warmed = False
_blocked_until = 0.0  # pausa partilhada por todas as threads depois de um 403/429


class Blocked(Exception):
    pass


def _session():
    s = getattr(_local, "s", None)
    if s is None and _cffi is not None:
        s = _local.s = _cffi.Session(impersonate="chrome")
    return s


def _raw(url, data=None, page=False):
    h = dict(HEADERS)
    if page:  # pedido de pagina (como abrir o mapa no browser)
        h.update({"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                  "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
                  "Upgrade-Insecure-Requests": "1"})
        h.pop("Origin", None); h.pop("Referer", None)
    elif data is not None:
        h["Content-Type"] = "application/json"
        h["Accept"] = "application/json"
    s = _session()
    if s is not None:
        r = s.request("POST" if data is not None else "GET", url, data=data, headers=h, timeout=30)
        if r.status_code >= 400:
            raise urllib.error.HTTPError(url, r.status_code, r.reason or "", r.headers, None)
        return r.content
    req = urllib.request.Request(url, data=data, headers=h)
    with _opener.open(req, timeout=30) as r:
        return r.read()


def warm_up():
    """Abre o mapa uma vez, como um browser, para receber os cookies do site."""
    global _warmed
    with _warm_lock:
        if _warmed:
            return
        _warmed = True
        try:
            _raw(BASE + "/map", page=True)
        except Exception as e:
            print(f"  aviso: nao foi possivel abrir {BASE}/map ({e})", flush=True)


def http(url, data=None, tries=6):
    global _blocked_until, _warmed
    warm_up()
    for a in range(tries):
        wait = _blocked_until - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            return _raw(url, data)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                if a == tries - 1:
                    raise Blocked(f"HTTP {e.code} em {url}") from e
                pausa = min(120, 10 * 2 ** a) + random.uniform(0, 3)  # 10s, 20s, 40s, 80s, 120s
                print(f"  site respondeu {e.code}; pausa de {pausa:.0f}s e nova tentativa ({a + 1}/{tries - 1})", flush=True)
                _blocked_until = max(_blocked_until, time.time() + pausa)
                if e.code == 403:  # renovar cookies
                    _warmed = False
                    _local.__dict__.pop("s", None)
                    warm_up()
                continue
            if a == tries - 1:
                raise
        except Exception:
            if a == tries - 1:
                raise
        time.sleep(2 * (a + 1))


# ---------- descodificador minimo de Mapbox Vector Tiles ----------
def _varint(b, p):
    r = s = 0
    while True:
        x = b[p]; p += 1
        r |= (x & 0x7F) << s; s += 7
        if not x & 0x80:
            return r, p


def _fields(b, start, end):
    p = start
    while p < end:
        tag, p = _varint(b, p)
        f, w = tag >> 3, tag & 7
        if w == 0:
            v, p = _varint(b, p); yield f, w, v
        elif w == 2:
            l, p = _varint(b, p); yield f, w, (p, p + l); p += l
        elif w == 1:
            yield f, w, struct.unpack_from("<d", b, p)[0]; p += 8
        elif w == 5:
            yield f, w, struct.unpack_from("<f", b, p)[0]; p += 4
        else:
            raise ValueError("wire type %d" % w)


def decode_mvt(b):
    layers = {}
    for f, w, v in _fields(b, 0, len(b)):
        if f != 3:
            continue
        name, keys, vals, feats, extent = "", [], [], [], 4096
        for f2, w2, v2 in _fields(b, *v):
            if f2 == 1: name = b[v2[0]:v2[1]].decode()
            elif f2 == 3: keys.append(b[v2[0]:v2[1]].decode())
            elif f2 == 4:
                val = None
                for f3, w3, v3 in _fields(b, *v2):
                    if f3 == 1: val = b[v3[0]:v3[1]].decode()
                    elif f3 == 6: val = (v3 >> 1) ^ -(v3 & 1)   # sint (zigzag)
                    elif f3 == 7: val = bool(v3)
                    else: val = v3
                vals.append(val)
            elif f2 == 5: extent = v2
            elif f2 == 2:
                tags, geom = [], []
                for f3, w3, v3 in _fields(b, *v2):
                    if f3 in (2, 4):
                        arr, p = [], v3[0]
                        while p < v3[1]:
                            x, p = _varint(b, p); arr.append(x)
                        if f3 == 2: tags = arr
                        else: geom = arr
                feats.append((tags, geom))
        out = []
        for tags, geom in feats:
            props = {keys[tags[i]]: vals[tags[i + 1]] for i in range(0, len(tags), 2)}
            x = y = 0
            if len(geom) >= 3:
                x = (geom[1] >> 1) ^ -(geom[1] & 1); y = (geom[2] >> 1) ^ -(geom[2] & 1)
            out.append((props, x / extent, y / extent))
        layers[name] = out
    return layers


def tile_of(lat, lon, z):
    n = 2 ** z
    r = math.radians(lat)
    return int((lon + 180) / 360 * n), int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)


ESTADOS = {}  # pk -> (estado no mapa, lat, lon)


def collect_ids(z=9):
    ids = set()

    def do(z, x, y):
        L = decode_mvt(http(f"{BASE}/api/proxy/rest/locations/tiles/elastic/{z}/{x}/{y}?currency=EUR"))
        hits, aggs = L.get("hits", []), L.get("aggs", [])
        if len(hits) < sum(p.get("_count", 0) for p, _, _ in aggs) and z < 16:  # tile cortado -> dividir
            for dx in (0, 1):
                for dy in (0, 1):
                    do(z + 1, 2 * x + dx, 2 * y + dy)
            return
        n2 = 2 ** z
        for p, u, v in hits:
            if "_id" not in p:
                continue
            pk = str(p["_id"]); ids.add(pk)
            lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + v) / n2))))
            ESTADOS[pk] = (p.get("current_status") or "UNKNOWN", lat, (x + u) / n2 * 360 - 180)

    for n, w, s, e in BOXES:
        (x0, y0), (x1, y1) = tile_of(n, w, z), tile_of(s, e, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                do(z, x, y)
    return ids


def fetch_location(pk):
    # O site devolve por vezes "null" quando recebe muitos pedidos: repetir com pausa.
    body = json.dumps({"operationName": "loc", "query": QUERY, "variables": {"pk": pk}}).encode()
    for a in range(6):
        try:
            j = json.loads(http(f"{BASE}/api/proxy/graphql", body))
            L = (j.get("data") or {}).get("chargingLocation")
            if L:
                return L
        except Blocked:
            print(f"  aviso: site bloqueou o posto {pk} (403); segue para o proximo", flush=True)
            return None
        except Exception:
            pass
        time.sleep(1.5 * (a + 1))
    print(f"  aviso: sem resposta para o posto {pk}", flush=True)
    return None


def summarise(L):
    conns = []
    for e in L["evses"]["edges"]:
        for c in e["node"]["connectors"]["edges"]:
            n = c["node"]; pc = {}
            for p in n.get("priceComponents") or []:
                t = p["__typename"]
                if "unitAmount" not in p:
                    continue
                k = {"ConsumptionRate": "kwh", "TimeRate": "min", "ParkingTimeRate": "parking", "ConnectionFee": "fee"}.get(t)
                if k:
                    pc[k] = pc.get(k, 0) + p["unitAmount"] / (p.get("currencyDetails") or {}).get("minorUnitConversion", 100)
                    if k == "kwh" and p.get("perUnit") not in (None, "kWh"):
                        pc["kwh_unit"] = p["perUnit"]
            conns.append({"kw": n.get("kilowatts"), "free": n.get("isChargingFree"),
                          "std": (n.get("standard") or {}).get("name"), **pc})
    return conns




# ======================================================================
#  Portugal + Espanha: recolha com retoma, CSV e atualizacao do site
# ======================================================================
PAISES = {
    "PRT": {"nome": "Portugal", "boxes": [
        (42.2, -9.6, 36.8, -6.1),     # continente
        (33.2, -17.4, 32.3, -16.2),   # Madeira
        (39.8, -31.4, 36.8, -24.9)]}, # Acores
    "ESP": {"nome": "Espanha", "boxes": [
        (43.9, -9.4, 35.2, 3.4),      # peninsula, Ceuta e Melilla
        (40.2, 1.1, 38.6, 4.4),       # Baleares
        (29.5, -18.2, 27.6, -13.3)]}, # Canarias
}
TH_MUDOU = 0.36  # so marca "mudou" se o preco antigo ou o novo estiver abaixo disto
AQUI = os.path.dirname(os.path.abspath(__file__))


STD_CURTO = {"IEC_62196_T2_COMBO": "CCS", "IEC_62196_T2": "T2", "CHADEMO": "CHAdeMO", "IEC_62196_T1": "T1",
             "IEC_62196_T1_COMBO": "CCS1", "TESLA_S": "Tesla", "TESLA_R": "Tesla", "DOMESTIC_F": "Schuko"}


def conectores_json(conns):
    """Lista compacta dos conectores do posto: [ficha, kW, EUR/kWh, ativacao, EUR/min, quantos], agrupados."""
    g = {}
    for c in conns:
        std = c.get("std") or ""
        std = STD_CURTO.get(std, "Domestica" if std.startswith("DOMESTIC") else ("Industrial" if std.startswith("IEC_60309") else std))
        kwh = None if ("kwh" not in c or c.get("kwh_unit") is not None) else round(c["kwh"], 4)
        if kwh is None and c.get("free"):
            kwh = 0
        k = (std, c.get("kw"), kwh, round(c.get("fee", 0), 4), round(c.get("min", 0), 4))
        g[k] = g.get(k, 0) + 1
    return json.dumps([list(k) + [n] for k, n in sorted(g.items(), key=lambda t: (-(t[0][1] or 0), str(t[0][0])))],
                      ensure_ascii=False, separators=(",", ":"))


def linha_posto(pk, L, lim):
    conns = summarise(L)
    kwh = [c["kwh"] for c in conns if "kwh" in c and c.get("kwh_unit") is None]
    ip = L.get("indicativePrice") or {}
    mu = (ip.get("currency") or {}).get("minorUnitConversion", 100)
    co = L.get("coordinates") or {}
    cheap = [c for c in conns if "kwh" in c and c.get("kwh_unit") is None and c["kwh"] < lim]
    return {
        "pais": L.get("country"), "id": pk,
        "nome": L.get("name"), "morada": L.get("address"), "codigo_postal": L.get("postalCode"),
        "cidade": L.get("city"), "operador": (L.get("operator") or {}).get("name"),
        "potencia_max_kw": L.get("maxConnectorSpeed"),
        "potencias_abaixo_limite_kw": ";".join(sorted({str(c["kw"]) for c in cheap})),
        "preco_kwh_min": min(kwh) if kwh else "", "preco_kwh_max": max(kwh) if kwh else "",
        "preco_min_abaixo_limite": min(c["kwh"] for c in cheap) if cheap else "",
        "taxa_por_min_max": max((c.get("min", 0) for c in cheap or conns), default=0),
        "taxa_ativacao_max": max((c.get("fee", 0) for c in cheap or conns), default=0),
        "preco_indicativo_site": (ip.get("minIndicativePrice") / mu) if ip.get("minIndicativePrice") is not None else "",
        "tarifa_complexa": ip.get("isComplexTariff"),
        "funciona_com_electroverse": L.get("isEjnLocation"),
        "n_conectores": len(conns), "lat": co.get("latitude"), "lon": co.get("longitude"),
        "mapa": f"{BASE}/map/{co.get('latitude')},{co.get('longitude')},17",
        "abaixo_limite": bool(cheap),
        "observacao": ("gratuito" if any(c.get("free") for c in cheap) else
                       "0 EUR/kWh mas cobra ativacao e/ou por minuto" if cheap and min(c["kwh"] for c in cheap) == 0 else ""),
        "conectores": conectores_json(conns),
    }


def recolher(paises, lim, workers, pasta, stamp):
    """Recolhe os postos; vai gravando num ficheiro .jsonl para poder retomar se parar."""
    global BOXES
    BOXES = [b for p in paises for b in PAISES[p]["boxes"]]
    prog = os.path.join(pasta, f"recolha_{'_'.join(paises).lower()}_{stamp}.jsonl")
    feitos = {}
    if os.path.exists(prog):
        with open(prog, encoding="utf-8") as f:
            for ln in f:
                try:
                    d = json.loads(ln); feitos[d["pk"]] = d["row"]
                except Exception:
                    pass
        print(f"A retomar a recolha de hoje: {len(feitos)} postos ja consultados ({prog}).", flush=True)
    print("A recolher postos do mapa..." + (" (modo curl_cffi)" if _cffi else ""), flush=True)
    try:
        ids = sorted(collect_ids())
    except Blocked as e:
        print(f"\nO site continua a recusar os pedidos ({e}).")
        print("Experimente: python -m pip install curl_cffi" if _cffi is None else "Espere uns minutos e corra de novo (retoma onde parou).")
        sys.exit(1)
    falta = [pk for pk in ids if pk not in feitos]
    print(f"{len(ids)} postos na zona; faltam consultar {len(falta)}. A consultar precos um a um...", flush=True)
    t0, n = time.time(), 0
    with open(prog, "a", encoding="utf-8") as out, ThreadPoolExecutor(workers) as ex:
        for pk, L in zip(falta, ex.map(fetch_location, falta)):
            n += 1
            if L is None:
                continue  # sem resposta: fica para a proxima vez que correr hoje
            row = linha_posto(pk, L, lim) if L.get("country") in paises else None
            if row:
                row["estado"] = ESTADOS.get(pk, ("",))[0]
            feitos[pk] = row
            out.write(json.dumps({"pk": pk, "row": row}, ensure_ascii=False) + "\n"); out.flush()
            if n % 250 == 0:
                v = n / (time.time() - t0); resta = (len(falta) - n) / v if v else 0
                print(f"  {n}/{len(falta)}  ({v:.1f} postos/s, faltam ~{resta/3600:.1f} h)", flush=True)
    sem = len([pk for pk in ids if pk not in feitos])
    if sem:
        print(f"  aviso: {sem} postos ficaram sem resposta. Pode correr de novo hoje para os tentar outra vez.")
    for pk, r in feitos.items():
        if r and pk in ESTADOS:
            r["estado"] = ESTADOS[pk][0]
    return [r for r in feitos.values() if r]


def gravar_csv(rows, lim, pasta, stamp, tag):
    fields = list(dict.fromkeys(k for r in rows for k in r))  # linhas retomadas de versoes antigas podem nao ter todas as colunas
    allf = os.path.join(pasta, f"electroverse_{tag}_todos_{stamp}.csv")
    cheapf = os.path.join(pasta, f"electroverse_{tag}_abaixo_{int(round(lim*100))}c_{stamp}.csv")
    for path, data in ((allf, rows), (cheapf, sorted([r for r in rows if r["abaixo_limite"]], key=lambda r: r["preco_min_abaixo_limite"]))):
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, delimiter=";", restval="")
            w.writeheader()
            for r in data:
                w.writerow({k: (f"{v:.2f}".replace(".", ",") if isinstance(v, float) and k not in ("lat", "lon") else v) for k, v in r.items()})
    return allf, cheapf


def ler_csv(path):
    f = lambda v: None if v in ("", None) else float(str(v).replace(",", "."))
    rows = []
    for r in csv.DictReader(open(path, encoding="utf-8-sig"), delimiter=";"):
        r = dict(r)
        for k in ("preco_kwh_min", "preco_kwh_max", "taxa_por_min_max", "taxa_ativacao_max", "potencia_max_kw"):
            v = f(r.get(k)); r[k] = "" if v is None else v
        r["lat"], r["lon"] = float(r["lat"]), float(r["lon"])
        r["funciona_com_electroverse"] = r.get("funciona_com_electroverse") in ("True", True)
        r["pais"] = {"PT": "PRT", "ES": "ESP"}.get(r.get("pais") or "PRT", r.get("pais") or "PRT")
        rows.append(r)
    return rows


def _num(v):
    if v in ("", None):
        return None
    return float(v)


COD = {"AVAILABLE": "A", "CHARGING": "C", "OUTOFORDER": "O", "UNKNOWN": "U"}


def para_pts(rows, lim):
    """Converte as linhas no formato do mapa (lista de 15 campos por posto)."""
    P = []
    for r in rows:
        if r.get("lat") in (None, "") or r.get("lon") in (None, ""):
            continue
        p, px = _num(r["preco_kwh_min"]), _num(r["preco_kwh_max"])
        a, t = _num(r["taxa_ativacao_max"]) or 0, _num(r["taxa_por_min_max"]) or 0
        if p is None: cat = "s"
        elif p == 0: cat = "g" if r["observacao"] == "gratuito" else "a"
        elif p < lim: cat = "p"
        else: cat = "c"
        pk = _num(r["potencia_max_kw"])
        pk = "" if pk is None else (int(pk) if pk == int(pk) else pk)
        rd = lambda v: None if v is None else round(v, 4)
        try:
            cj = json.loads(r.get("conectores") or "null")
        except Exception:
            cj = None
        P.append([r["nome"] or "", r["morada"] or "", r["codigo_postal"] or "", r["cidade"] or "", r["operador"] or "",
                  pk, r["potencias_abaixo_limite_kw"] or "", rd(p), rd(px), rd(a), rd(t), cat,
                  float(r["lat"]), float(r["lon"]), 1 if r["funciona_com_electroverse"] else 0,
                  cj, COD.get(r.get("estado") or "", None), r.get("pais") or "PRT"])
    return P


def marcar_mudancas(P, antigos, paises_antes):
    """Indice 15: None = igual; preco antigo; -1 = antes sem preco; 'novo' = posto novo barato.
    Indice 16: estado; indice 17: conectores [ficha, kW, EUR/kWh, ativacao, EUR/min, quantos]."""
    key = lambda la, lo: (round(la, 5), round(lo, 5))
    porc = {}
    for o in antigos:
        porc.setdefault(key(o[12], o[13]), []).append(o)
    usados, n, morad = set(), 0, 0
    for x in P:
        pais = x.pop()  # tira o pais (o mapa nao o usa)
        est = x.pop()   # estado: volta a entrar no fim (indice 16)
        cj = x.pop() if len(x) > 15 else None  # conectores: indice 17
        cand = porc.get(key(x[12], x[13]), [])
        o = next((c for c in cand if id(c) not in usados and c[0][:25] == x[0][:25]), None) or \
            next((c for c in cand if id(c) not in usados), None)
        ant = None
        if o is not None:
            usados.add(id(o))
            if ("..." in x[1] or "\u2026" in x[1]) and "..." not in o[1]:
                x[1] = o[1]; morad += 1  # o site corta moradas: manter a antiga
            op, np_ = o[7], x[7]
            dif = (op is None) != (np_ is None) or (op is not None and abs(op - np_) >= 0.005)
            if dif and ((op is not None and op < TH_MUDOU) or (np_ is not None and np_ < TH_MUDOU)):
                ant = op if op is not None else -1
        elif pais in paises_antes and x[7] is not None and x[7] < TH_MUDOU:
            ant = "novo"
        x.append(ant)
        x.append(est)
        x.append(cj)
        n += ant is not None
    return n, morad


def _rep(s, a, b, obrig=True):
    if a not in s:
        if obrig:
            raise SystemExit(f"Nao encontrei no index.html o trecho: {a[:70]!r}")
        return s
    return s.replace(a, b)


def atualizar_pagina(html, P, paises, prev, hoje, nmud):
    import re
    i = html.find("const PTS=")
    j = html.find("];</script>", i) + 2
    if i < 0 or j < 2:
        raise SystemExit("Nao encontrei 'const PTS=' no index.html")
    pts = json.dumps(P, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = html[:i] + "const PTS=" + pts + ";" + html[j:]
    nome = " e ".join(PAISES[p]["nome"] for p in paises)
    html = re.sub(r"Carregadores Electroverse em [^<\"(]*?(?= \(mapa|</h1>)", "Carregadores Electroverse em " + nome, html)
    html = re.sub(r"(postos da Electroverse|postos de carregamento de carros elétricos) em [A-Za-zçãé ]+?(?=[;,]| com )",
                  lambda m: m.group(1) + " em " + nome, html)
    html = re.sub(r"preços recolhidos a \d\d/\d\d/\d{4}", "preços recolhidos a " + hoje, html)
    html = re.sub(r"Só os que mudaram desde \d\d/\d\d \(\d+\)", f"Só os que mudaram desde {prev} ({nmud})", html)
    html = re.sub(r"<b>Em \d\d/\d\d</b>", f"<b>Em {prev}</b>", html)
    html = re.sub(r"preço mudou desde \d\d/\d\d", "preço mudou desde " + prev, html)
    html = re.sub(r"countrycodes=[a-z,]+&", "countrycodes=" + ",".join({"PRT": "pt", "ESP": "es"}[p] for p in paises) + "&", html)
    html = re.sub(r'<meta name="ev-paises" content="[^"]*">\n?', "", html)
    html = html.replace("<title>", f'<meta name="ev-paises" content="{",".join(paises)}">\n<title>', 1)
    if "ESP" in paises and 'id="ve"' not in html:
        html = _rep(html, '<button id="vc">Continente</button>', '<button id="vc">Portugal</button>')
        html = _rep(html, '<button id="va">Açores</button>',
                    '<button id="va">Açores</button><button id="ve">Espanha</button><button id="vb">Baleares</button><button id="vk">Canárias</button>')
        html = _rep(html, ".views{display:flex;gap:6px}", ".views{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}")
        html = _rep(html, "AZO=[[36.9,-31.3],[39.8,-25]];",
                    "AZO=[[36.9,-31.3],[39.8,-25]],ESP=[[36,-9.3],[43.8,3.3]],BAL=[[38.6,1.15],[40.1,4.35]],CAN=[[27.6,-18.2],[29.45,-13.4]],IB=[[36.2,-9.55],[43.8,3.3]];")
        html = _rep(html, ".fitBounds(CONT);\nconst rnd=", ".fitBounds(IB);\nconst rnd=")
        html = _rep(html, "$('va').addEventListener('click',()=>map.fitBounds(AZO));",
                    "$('va').addEventListener('click',()=>map.fitBounds(AZO));\n$('ve').addEventListener('click',()=>map.fitBounds(ESP));$('vb').addEventListener('click',()=>map.fitBounds(BAL));$('vk').addEventListener('click',()=>map.fitBounds(CAN));")
    return garantir_estado_ui(html, time.strftime("%d/%m %H:%M"))


def aplicar_assinaturas(html):
    """Acrescenta as assinaturas PowerDot (-25%) e IONITY (-40%) no preco do kWh, com caixas de seleção. Idempotente."""
    if 'id="subpd"' in html:
        t = "try{const sv=JSON.parse(localStorage.getItem('ev-f2')||'{}');sv.cat=Object.assign({},st.cat,sv.cat);Object.assign(st,sv,{shown:60})}catch(e){}"
        if "typeof st.sub" not in html and html.count(t) == 1:  # versoes anteriores: normalizar o valor guardado
            html = html.replace(t, t + "\nif(!st.sub||typeof st.sub!=='object')st.sub={pd:false,io:false};")
        return html
    def R(a, b):
        nonlocal html
        c = html.count(a)
        if c != 1:
            raise SystemExit(f"Assinaturas: trecho nao encontrado ou repetido ({c}): {a[:70]!r}")
        html = html.replace(a, b)
    R('<label class="es">Estado <select id="es"',
      '<label class="ck"><input type="checkbox" id="subpd">Assinatura PowerDot (−25% kWh)</label>\n'
      '  <label class="ck"><input type="checkbox" id="subio">Assinatura IONITY (−40% kWh)</label>\n'
      '  <label class="es">Estado <select id="es"')
    R("const st={cat:{p:true,a:true,g:true,c:true,s:false},mx:MXA,op:'',loc:'',kw:0,na:false,ch:false,es:0,shown:60};",
      "const st={cat:{p:true,a:true,g:true,c:true,s:false},mx:MXA,op:'',loc:'',kw:0,na:false,ch:false,es:0,sub:{pd:false,io:false},shown:60};\n"
      "const SUBS={pd:{op:'Powerdot',d:0.25},io:{op:'IONITY',d:0.40}};\n"
      "const disc=r=>{for(const k in SUBS){if(st.sub[k]&&r[4]===SUBS[k].op)return SUBS[k].d}return 0};\n"
      "const ep=r=>r[7]==null?null:r[7]*(1-disc(r));\n"
      "const catOf=r=>(r[7]==null||r[7]===0)?r[11]:(ep(r)<0.20?'p':'c');")
    R("const colorOf=r=>(r[11]==='c'&&r[7]!=null&&r[7]<0.40)?(r[7]<0.30?'#2a9d8f':'#e9c46a'):COL[r[11]];",
      "const colorOf=r=>{const k=catOf(r),e=ep(r);return (k==='c'&&e!=null&&e<0.40)?(e<0.30?'#2a9d8f':'#e9c46a'):COL[k]};")
    R("st.cat[r[11]]&&(r[7]==null||st.mx>=MXA||r[7]<=st.mx+1e-9)",
      "st.cat[catOf(r)]&&(ep(r)==null||st.mx>=MXA||ep(r)<=st.mx+1e-9)")
    R("(x[0][7]??9)-(y[0][7]??9)", "(ep(x[0])??9)-(ep(y[0])??9)")
    R("span class=\"pr\">${r[7]==null?'—':eur(r[7])}", "span class=\"pr\">${ep(r)==null?'—':eur(ep(r))}")
    R("r[7]!=null&&r[14]", "ep(r)!=null&&r[14]")
    R("sc:RT.off[i]+r[7]*20", "sc:RT.off[i]+ep(r)*20")
    R('<option value="0">Qualquer potência</option>', '<option value="0">Qualquer potência</option><option value="-22">Até 22 kW (AC)</option>')
    R("(+r[5]||0)>=st.kw", "(st.kw<0?((+r[5]||0)>0&&(+r[5]||0)<=-st.kw):(+r[5]||0)>=st.kw)")
    R("<tr><td>Preço mais alto no posto</td><td>${k(px)}</td></tr>",
      "<tr><td>Preço mais alto no posto</td><td>${k(px==null?null:px*(1-disc(r)))}</td></tr>")
    R("<tr><td>Preço mais baixo</td><td>${k(p)}</td></tr>",
      "<tr><td>Preço mais baixo</td><td>${k(ep(r))}${disc(r)?'<br><small>(tabela '+k(p)+', −'+Math.round(disc(r)*100)+'% assinatura)</small>':''}</td></tr>")
    R("<span class=\"tag\" style=\"background:${colorOf(r)}\">${LAB[c]}",
      "<span class=\"tag\" style=\"background:${colorOf(r)}\">${LAB[catOf(r)]}")
    R("const save=()=>{try{localStorage.setItem('ev-f2',JSON.stringify({cat:st.cat,mx:st.mx,op:st.op,kw:st.kw,na:st.na,ch:st.ch,es:st.es}))}catch(e){}};",
      "const save=()=>{try{localStorage.setItem('ev-f2',JSON.stringify({cat:st.cat,mx:st.mx,op:st.op,kw:st.kw,na:st.na,ch:st.ch,es:st.es,sub:st.sub}))}catch(e){}};")
    R("$('es').addEventListener('change',e=>{st.es=+e.target.value;st.shown=60;render()});",
      "$('es').addEventListener('change',e=>{st.es=+e.target.value;st.shown=60;render()});\n"
      "$('subpd').addEventListener('change',e=>{st.sub.pd=e.target.checked;st.shown=60;render()});\n"
      "$('subio').addEventListener('change',e=>{st.sub.io=e.target.checked;st.shown=60;render()});")
    R("$('es').value=st.es;", "$('es').value=st.es;$('subpd').checked=!!st.sub.pd;$('subio').checked=!!st.sub.io;")
    # Assinaturas: normaliza o valor guardado (versao antiga guardava st.sub como texto)
    R("try{const sv=JSON.parse(localStorage.getItem('ev-f2')||'{}');sv.cat=Object.assign({},st.cat,sv.cat);Object.assign(st,sv,{shown:60})}catch(e){}",
      "try{const sv=JSON.parse(localStorage.getItem('ev-f2')||'{}');sv.cat=Object.assign({},st.cat,sv.cat);Object.assign(st,sv,{shown:60})}catch(e){}\nif(!st.sub||typeof st.sub!=='object')st.sub={pd:false,io:false};")
    R("  ord.forEach(i=>{const mk=marks[i],v=on.has(i);if(v&&!map.hasLayer(mk))mk.addTo(map);else if(!v&&map.hasLayer(mk))mk.remove()});",
      "  ord.forEach(i=>{const mk=marks[i],v=on.has(i);if(v&&!map.hasLayer(mk))mk.addTo(map);else if(!v&&map.hasLayer(mk))mk.remove()});\n"
      "  P.forEach((r,i)=>{if(marks[i])marks[i].setStyle({fillColor:colorOf(r)})});")
    R("Os preços na Electroverse mudam:",
      "Assinaturas: com PowerDot ou IONITY marcadas, o preço do kWh desses postos desce 25% ou 40%; os filtros, a ordem, as cores e as rotas usam esse preço (o preço de tabela aparece no posto). Os preços na Electroverse mudam:")
    return html

def garantir_estado_ui(html, quando):
    """Acrescenta (uma so vez) o filtro de estado no mapa e a verificacao ao vivo das paragens das rotas."""
    import re
    if 'id="es"' not in html:
        html = _rep(html, '<label class="ck"><input type="checkbox" id="na">Sem taxa de ativação</label>',
            '<label class="ck"><input type="checkbox" id="na">Sem taxa de ativação</label>\n'
            '  <label class="es">Estado <select id="es" aria-label="Estado dos postos"><option value="0">Todos</option>'
            '<option value="1">Sem fora de serviço</option><option value="2">Só livres ou a carregar</option></select>'
            '<small id="esd"></small></label>')
        html = _rep(html, "label.ck input{width:20px;height:20px;accent-color:var(--p)}",
            "label.ck input{width:20px;height:20px;accent-color:var(--p)}\n"
            "label.es{display:flex;align-items:center;gap:6px;font-size:14px}label.es small{color:var(--mute);font-size:12px}")
        html = _rep(html, "const MXA=0.8,", "const ESD='',ESL={A:'livre',C:'a carregar',O:'fora de serviço',U:'sem estado'};\nconst MXA=0.8,")
        html = _rep(html, "na:false,ch:false,shown:60};", "na:false,ch:false,es:0,shown:60};")
        html = _rep(html, "kw:st.kw,na:st.na,ch:st.ch}))", "kw:st.kw,na:st.na,ch:st.ch,es:st.es}))")
        html = _rep(html, "$('na').checked=st.na;$('ch').checked=st.ch;", "$('na').checked=st.na;$('ch').checked=st.ch;$('es').value=st.es;")
        html = _rep(html, "$('kw').addEventListener('change',e=>{st.kw=+e.target.value;st.shown=60;render()});",
            "$('kw').addEventListener('change',e=>{st.kw=+e.target.value;st.shown=60;render()});\n"
            "$('es').addEventListener('change',e=>{st.es=+e.target.value;st.shown=60;render()});\n"
            "$('esd').textContent=ESD?'('+ESD+')':'';")
        html = _rep(html, "function filt(){",
            "const esOk=(r,i)=>!(RT.bad&&RT.bad.has(i))&&(st.es==0||(st.es==1?r[16]!=='O':r[16]==='A'||r[16]==='C'));\nfunction filt(){")
        html = _rep(html, "&&(!st.na||!r[9]))", "&&(!st.na||!r[9])&&esOk(r,i))")
        html = _rep(html, "const [n,m,cp,l,o,pk,pc,p,px,a,t,c,la,lo,ev,ant]=r;", "const [n,m,cp,l,o,pk,pc,p,px,a,t,c,la,lo,ev,ant,es]=r;")
        html = _rep(html, "<tr><td>Operador</td>", "${es?`<tr><td>Estado (${ESD})</td><td>${ESL[es]}</td></tr>`:''}<tr><td>Operador</td>")
        html = _rep(html, "const c=corr(base.geometry.coordinates);RT.off=c.off;", "RT.bad=null;const c=corr(base.geometry.coordinates);RT.off=c.off;")
        html = _rep(html, "    const {stops,gap}=car?pickStops(c.km,first,au):{stops:[],gap:null};",
            "    let {stops,gap}=car?pickStops(c.km,first,au):{stops:[],gap:null},trocas=0;\n"
            "    if(st.es>0&&stops.length){RT.bad=new Set();msg('A confirmar o estado das paragens…');for(let k=0;k<3;k++){const bad=await vivo(stops,st.es);if(!bad.length)break;"
            "bad.forEach(i=>RT.bad.add(i));trocas+=bad.length;cur=filt();({stops,gap}=pickStops(c.km,first,au))}}")
        html = _rep(html, "    const pc=v=>Math.round(v)+' %';",
            "    if(trocas)h+=`<div>${trocas} ${trocas>1?'paragens trocadas por estarem':'paragem trocada por estar'} fora de serviço neste momento.</div>`;\n"
            "    const pc=v=>Math.round(v)+' %';")
        html = _rep(html, "async function rota(){",
            "async function vivo(stops,lv){try{const j=await getJ('/.netlify/functions/estado?p='+stops.slice(0,12).map(x=>x.r[12]+','+x.r[13]).join(';'),20000);\n"
            "  return j.map((v,k)=>{if(!v)return null;const e=v.evses;let off=false;\n"
            "    if(e){const ok=(e.AVAILABLE||0)+(e.CHARGING||0);off=!ok&&(lv==2||(e.OUTOFORDER||0)>0)}\n"
            "    else if(v.estado)off=v.estado==='OUTOFORDER'||(lv==2&&v.estado!=='AVAILABLE'&&v.estado!=='CHARGING');\n"
            "    return off?stops[k].i:null}).filter(i=>i!=null)}catch(e){return []}}\n"
            "async function rota(){")
        html = _rep(html, "$('rcl').addEventListener('click',()=>{RT.off=RT.at=null;", "$('rcl').addEventListener('click',()=>{RT.off=RT.at=RT.bad=null;")
        html = _rep(html, " Os preços na Electroverse mudam:",
            " O estado de cada posto (livre, a carregar, fora de serviço) é o da última atualização, indicada junto ao filtro Estado; nas rotas, com esse filtro ligado, as paragens são confirmadas ao vivo no site publicado. Os preços na Electroverse mudam:")
    html = re.sub(r"const ESD='[^']*'", "const ESD='" + quando + "'", html)
    html = html.replace("/.netlify/functions/estado?p=", "/estado?p=")  # Cloudflare Pages: funcao em functions/estado.js
    html = aplicar_assinaturas(html)
    html = aplicar_vias(html)
    html = aplicar_mudancas_ui(html)
    html = aplicar_extras_ui(html)
    return html


def aplicar_vias(s):
    """Paragens intermedias: uma caixa por paragem, cada uma pesquisada; aparece nova caixa ao preencher a ultima."""
    if 'id="rvs"' in s:
        return s
    def R(a,b):
        nonlocal s
        c=s.count(a)
        assert c==1,(a[:70],c)
        s=s.replace(a,b)
    i=s.find('<input id="rd"'); end=s.find('</div>',i)+len('</div>')
    s=s[:end]+'\n  <div id="rvs"><input class="rvi" placeholder="Paragem intermédia (opcional)" aria-label="Paragem intermédia" autocomplete="off"></div>'+s[end:]
    R("</head>","<style>#rvs{display:flex;flex-direction:column;gap:6px;flex:1 1 260px;max-width:400px}#rvs input{width:auto;height:auto;accent-color:initial;flex:1;min-height:44px;font:inherit;font-size:16px;padding:0 12px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);max-width:100%}</style></head>")
    R("const RF=['ro','rd','rdv',","const RF=['ro','rd','rdv',")
    R("    try{o=await geo(to);d=await geo(td)}catch(e){msg(e.message,1);return}",
      "    let vias=[];try{o=await geo(to);d=await geo(td);for(const el of document.querySelectorAll('#rvs input')){const l=el.value.trim();if(l)vias.push(await geo(l))}}catch(e){msg(e.message,1);return}")
    R("base=await osrm([o,d])","base=await osrm([o,...vias,d])")
    R("    stops.forEach((x,k)=>RT.si[x.i]=k+1);",
      "    stops.forEach((x,k)=>RT.si[x.i]=k+1);\n"
      "    const todas=[...vias.map(v=>({lat:v.lat,lon:v.lon,km:kmDe(v,base)})),...stops.map(x=>({lat:x.r[12],lon:x.r[13],km:x.km}))].sort((a,b)=>a.km-b.km);")
    R("    if(stops.length){try{fin=await osrm([o,...stops.map(x=>({lat:x.r[12],lon:x.r[13]})),d])}catch(e){console.error(e);fail=true}}",
      "    if(stops.length||vias.length){try{fin=await osrm([o,...todas,d])}catch(e){console.error(e);fail=true}}")
    R("(stops.length?'&waypoints='+encodeURIComponent(stops.map(x=>x.r[12]+','+x.r[13]).join('|')):'')",
      "(todas.length?'&waypoints='+encodeURIComponent(todas.map(x=>x.lat+','+x.lon).join('|')):'')")
    R("    if(stops.length&&!fail)h+=`", "    if(stops.length&&!fail)h+=`")
    R("mais ${fkm(Math.max(0,tot-base.distance/1000))} que o caminho direto`",
      "mais ${fkm(Math.max(0,tot-base.distance/1000))} que o caminho ${vias.length?'com as paragens intermédias':'direto'}`")
    R("async function rota(){",
      "function kmDe(p,base){const co=base.geometry.coordinates;let best=Infinity,bk=0,c=0;const kx=111.32*Math.cos(p.lat*Math.PI/180),ky=110.574,px=p.lon*kx,py=p.lat*ky;\n"
      "  for(let i=1;i<co.length;i++){const ax=co[i-1][0]*kx,ay=co[i-1][1]*ky,bx=co[i][0]*kx,by=co[i][1]*ky,dx=bx-ax,dy=by-ay,l2=dx*dx+dy*dy;let t=l2?((px-ax)*dx+(py-ay)*dy)/l2:0;t=t<0?0:t>1?1:t;const d=Math.hypot(px-ax-t*dx,py-ay-t*dy),seg=Math.sqrt(l2);if(d<best){best=d;bk=c+t*seg}c+=seg}\n"
      "  return bk}\n"
      "function vaiaVias(){const box=$('rvs');const ins=[...box.querySelectorAll('input')];\n"
      "  for(const x of ins.slice(0,-1)){if(!x.value.trim())x.remove()}\n"
      "  const last=box.querySelector('input:last-of-type')||box.querySelector('input');\n"
      "  if(!last||last.value.trim()){const n=document.createElement('input');n.className='rvi';n.placeholder='Paragem intermédia (opcional)';n.setAttribute('aria-label','Paragem intermédia');n.autocomplete='off';box.appendChild(n)}}\n"
      "$('rvs').addEventListener('input',vaiaVias);\n"
      "async function rota(){")
    return s


def estados_no_pts(P, paises):
    """Le so os mosaicos do mapa (rapido) e poe o estado atual em cada posto (indice 16)."""
    global BOXES
    BOXES = [b for p in paises for b in PAISES[p]["boxes"]]
    ESTADOS.clear()
    collect_ids()
    grid = {}
    for st, la, lo in ESTADOS.values():
        grid.setdefault((int(la * 200), int(lo * 200)), []).append((st, la, lo))
    n = 0
    for x in P:
        while len(x) < 17:
            x.append(None)
        best, bd = None, 60.0
        a, b = int(x[12] * 200), int(x[13] * 200)
        for da in (-1, 0, 1):
            for db in (-1, 0, 1):
                for st, la, lo in grid.get((a + da, b + db), []):
                    d = math.hypot((la - x[12]) * 111320, (lo - x[13]) * 111320 * math.cos(math.radians(x[12])))
                    if d < bd:
                        bd, best = d, st
        x[16] = COD.get(best) if best else None
        n += best is not None
    return n, len(ESTADOS)



SITE_URL = "https://electro-estado-carregadores.pages.dev/"

MUD_HTML = """<!--mud--><details class="rt" id="mud"><summary>🔔 Mudanças de preço <small id="muds"></small></summary>
<div class="mudb"><label>Dia <select id="mudd" aria-label="Dia das mudanças"></select></label> <small>Comparado com a recolha anterior. Só entram postos que estão ou estavam abaixo de 0,36 €/kWh. Toca num posto para o ver no mapa.</small><div id="mudl"></div></div></details><!--/mud-->
"""
MUD_CSS = """<style id="mudcss">#mud summary{flex-wrap:wrap;padding:6px 16px;max-width:100%;box-sizing:border-box}#mud summary small{font-weight:400;opacity:.85}.mudb{margin-top:10px;font-size:14px;max-width:1100px}.mudb h4{margin:14px 0 4px;font-size:15px}.mudb ul{list-style:none;margin:0;padding:0;columns:2 320px;column-gap:28px}.mudb li{padding:6px 0;border-bottom:1px solid var(--line);break-inside:avoid;display:flex;flex-wrap:wrap;justify-content:space-between;gap:2px 10px}.mudb li>:first-child{min-width:0;flex:1 1 200px}.mudb li button{all:unset;cursor:pointer;text-decoration:underline dotted}.mudb .mpr{white-space:nowrap;margin-left:auto;font-weight:700;font-variant-numeric:tabular-nums}.mudb .mb{color:#1a7f37}.mudb .mc{color:#cf222e}.mudb select{font:inherit;min-height:36px;margin-right:8px}.mudb p{color:var(--mute)}</style>"""
MUD_JS = r"""/*mud*/
const MUD={L:[],d:'',ix:null};
const mpf=v=>v===''||v==null?null:parseFloat(String(v).replace(',','.'));
const mfd=d=>d.split('-').reverse().slice(0,2).join('/');
const mcsv=l=>{const o=[];let c='',q=false;for(let i=0;i<l.length;i++){const ch=l[i];if(q){if(ch==='"'){if(l[i+1]==='"'){c+='"';i++}else q=false}else c+=ch}else if(ch==='"')q=true;else if(ch===';'){o.push(c);c=''}else c+=ch}o.push(c);return o};
function mudIdx(){if(MUD.ix)return MUD.ix;const m=new Map();P.forEach((r,i)=>m.set(r[0]+'|'+r[1]+'|'+r[2],i));if(P.length)MUD.ix=m;return m}
function mudCls(c){const t=c[1],a=mpf(c[7]),d=mpf(c[8]);if(t==='novo')return 'n';if(t==='saiu')return 's';if(a==null&&d!=null)return 'n';if(d==null)return 's';return d<a-0.0001?'b':d>a+0.0001?'c':null}
function mudRender(){
  const rows=MUD.L.filter(c=>c[0]===MUD.d),G={b:[],c:[],n:[],s:[]};
  rows.forEach(c=>{const k=mudCls(c);if(k)G[k].push(c)});
  G.b.sort((x,y)=>mpf(x[8])-mpf(y[8]));G.c.sort((x,y)=>(mpf(y[8])-mpf(y[7]))-(mpf(x[8])-mpf(x[7])));G.n.sort((x,y)=>(mpf(x[8])??9)-(mpf(y[8])??9));
  const ix=mudIdx(),k2=v=>v==null?'sem preço':eur(v);
  const item=(c,g)=>{const i=ix.get(c[2]+'|'+c[3]+'|'+c[4]),a=mpf(c[7]),p=mpf(c[8]);
    const pr=g==='n'?(c[1]==='novo'?'novo · ':'passou a ter preço · ')+k2(p):(g==='s'&&c[1]==='saiu')?'saiu do mapa'+(a!=null?' (era '+eur(a)+')':''):k2(a)+' → '+k2(p);
    const nm='<b>'+esc(c[2])+'</b> · '+esc(c[6])+' · '+esc(c[5]);
    return `<li>${i!=null?`<button data-mi="${i}">${nm}</button>`:`<span>${nm}</span>`}<span class="mpr ${g==='b'?'mb':g==='c'?'mc':''}">${pr}</span></li>`};
  const sec=(g,t)=>G[g].length?`<h4>${t} (${G[g].length})</h4><ul>${G[g].map(c=>item(c,g)).join('')}</ul>`:'';
  $('mudl').innerHTML=rows.length?sec('b','⬇️ Ficaram mais baratos')+sec('c','⬆️ Ficaram mais caros')+sec('n','🆕 Novos ou passaram a ter preço')+sec('s','➖ Saíram ou ficaram sem preço'):'<p>Sem mudanças neste dia.</p>';
  return G;
}
fetch('historico.csv',{cache:'no-cache'}).then(x=>x.ok?x.text():'').then(t=>{
  MUD.L=t.replace(/^\uFEFF/,'').split(/\r?\n/).slice(1).filter(Boolean).map(mcsv);
  const D=[...new Set(MUD.L.map(c=>c[0]))].sort().reverse();
  if(!D.length){$('mud').hidden=true;return}
  MUD.d=D[0];
  $('mudd').innerHTML=D.map(d=>`<option value="${d}">${mfd(d)}</option>`).join('');
  $('mudd').addEventListener('change',e=>{MUD.d=e.target.value;mudRender()});
  const G=mudRender();
  $('muds').textContent=`· ${mfd(D[0])}: ${G.b.length} mais baratos, ${G.c.length} mais caros, ${G.n.length} novos`;
  if(location.hash==='#mudancas'){$('mud').open=true;$('mud').scrollIntoView()}
}).catch(()=>{$('mud').hidden=true});
$('mudl').addEventListener('click',e=>{const b=e.target.closest('button[data-mi]');if(!b)return;const mk=marks[+b.dataset.mi];if(!mk)return;if(!map.hasLayer(mk))mk.addTo(map);map.setView(mk.getLatLng(),15);mk.openPopup();if(innerWidth<=900)$('map').scrollIntoView({behavior:'smooth',block:'start'})});
/*/mud*/
"""


def aplicar_mudancas_ui(html):
    """Seccao 'Mudancas de preco' (le historico.csv). Retira a versao anterior e volta a pôr a atual: idempotente."""
    import re
    html = re.sub(r"<!--mud-->.*?<!--/mud-->\n?", "", html, flags=re.S)
    html = re.sub(r'<style id="mudcss">.*?</style>', "", html, flags=re.S)
    html = re.sub(r"/\*mud\*/.*?/\*/mud\*/\n?", "", html, flags=re.S)
    html = _rep(html, '<div class="wrap">', MUD_HTML + '<div class="wrap">')
    html = _rep(html, "</head>", MUD_CSS + "</head>")
    html = _rep(html, "// ---------- Rotas ----------", MUD_JS + "// ---------- Rotas ----------")
    return html


X_HTML_F = """<!--xf--><span class="xk" role="group" aria-label="Potência"><button type="button" class="xkc" data-k="ac" aria-pressed="true">AC até 22 kW</button><button type="button" class="xkc" data-k="dc" aria-pressed="true">DC rápido até 149 kW</button><button type="button" class="xkc" data-k="hp" aria-pressed="true">DC ultra 150 kW+</button></span>
  <details class="xop" id="xop"><summary id="xops">Operadores: todos</summary><div class="xopp"><input type="search" id="xopq" placeholder="Procurar operador" aria-label="Procurar operador"><div class="xopb"><button type="button" id="xopa">Todos</button><button type="button" id="xopn">Nenhum</button></div><div class="xopl" id="xopl"></div></div></details>
  <button type="button" class="xfav" id="xfav" aria-pressed="false">★ Favoritos <span id="xfn">0</span></button>
  <label class="rg">Ordenar <select id="xord" aria-label="Ordenar a lista"><option value="p">Preço do kWh</option><option value="c">Custo do carregamento</option><option value="d">Mais perto de mim</option></select></label>
  <span class="xcf" role="group" aria-label="Carregamento para o custo estimado">⚡ <select id="xcar" aria-label="Carro"><option value="ford">Ford Explorer EV</option><option value="kia">Kia e-Niro 2019</option><option value="out">Outro carro</option></select> de <input type="number" id="xsa" min="0" max="99" step="5" inputmode="numeric" aria-label="Bateria ao chegar (%)"> a <input type="number" id="xsb" min="1" max="100" step="5" inputmode="numeric" aria-label="Carregar até (%)"> %</span>
  <details class="xop xcfp" id="xcfp"><summary title="Preço em casa e perdas de carregamento">⚙️ Casa e perdas</summary><div class="xopp"><b>🏠 Carregar em casa</b><label>Preço <input type="number" id="xhp" min="0" max="2" step="0.005" inputmode="decimal"> €/kWh</label><label>Potência do carregador <input type="number" id="xhk" min="1" max="22" step="0.1" inputmode="decimal"> kW</label><b>Perdas do <span id="xlcn"></span></b><small>Energia que se perde entre a rede e a bateria, por velocidade de carga. Mudas o carro no ⚡.</small><div id="xll"></div><button type="button" id="xlr">Repor valores típicos</button></div></details>
  <button type="button" class="xfav" id="xinst" hidden>📲 Instalar app</button>
  <!--/xf-->"""
X_HTML_R = """<!--xr--><span class="xrt"><label class="rg">Paragens <select id="xpm" aria-label="Como escolher as paragens"><option value="c">Mais barato no total</option><option value="p">Mais perto da rota</option></select></label><label class="rg">O teu tempo vale <input type="number" id="xtv" min="0" max="100" step="1" inputmode="decimal" aria-label="Valor do tempo em euros por hora"> €/h</label><select id="xrs" aria-label="Rotas guardadas"><option value="">Rotas guardadas</option></select><button type="button" id="xrsv" class="cl">☆ Guardar rota</button><button type="button" id="xrdl" class="cl" title="Apagar a rota escolhida" aria-label="Apagar a rota escolhida" hidden>🗑</button></span><!--/xr-->"""
X_ALERTAS = """<!--xal--><details class="rt" id="xal"><summary>⭐ Alertas dos favoritos <small id="xals"></small></summary><div class="xalb">
<p>Avisos no telemóvel (app ntfy, o mesmo tópico das mudanças de preço) para os teus favoritos: quando o preço desce abaixo do limite que escolheres, quando sobe muito e quando o posto fica fora de serviço (ou volta a funcionar).</p>
<div id="xall"></div>
<p><button type="button" id="xalc" class="go">📋 Copiar alertas.csv</button> <small id="xalm"></small></p><textarea id="xalt" hidden rows="5" aria-label="Conteúdo do alertas.csv"></textarea>
<p class="xalh"><b>Com ☁️ Guardar no site ligado e o segredo SYNC_CODE no GitHub, não precisas de mais nada.</b> Sem isso: no GitHub abre o ficheiro <b>alertas.csv</b> (na primeira vez: Add file &gt; Create new file, com esse nome), apaga o que lá estiver, cola e carrega em Commit changes. Repete quando mudares os favoritos ou os limites: os favoritos ficam neste browser e o GitHub só vê o que colares lá.</p></div></details><!--/xal-->
"""
X_LOG = """<!--xlg--><details class="rt" id="xsyp"><summary>☁️ Guardar no site <small id="xsys"></small></summary><div class="xalb">
<p>Guarda os favoritos, alertas, carregamentos, rotas e definições no site, ligados a um código pessoal. Usa o mesmo código no PC e no telemóvel para teres tudo igual nos dois. Guarda o código num sítio seguro: quem o tiver vê e muda estes dados.</p>
<p class="xlgh"><label>Código pessoal <input type="text" id="xsyc" autocomplete="off" spellcheck="false" style="width:16em"></label> <button type="button" id="xsyg" class="cl">Gerar código</button> <button type="button" id="xsyl" class="go">Ligar</button> <button type="button" id="xsyd" class="cl" hidden>Desligar neste aparelho</button></p>
<p class="xalh">Para os avisos do telemóvel usarem estes favoritos e limites (sem o alertas.csv), põe o mesmo código no GitHub: Settings &gt; Secrets and variables &gt; Actions &gt; New repository secret, com o nome SYNC_CODE.</p></div></details>
<details class="rt" id="xlgp"><summary>📒 Os meus carregamentos <small id="xlgs"></small></summary><div class="xalb">
<p>Regista cada carregamento num posto (botão 🔌 no posto, já preenchido com a estimativa) ou em casa (aqui em baixo). Fica guardado neste browser e, se ligares ☁️ Guardar no site, também no site; podes ainda exportar para CSV. O resumo mostra a poupança fora de casa e a poupança em casa, as duas face a um preço público de referência (o que pagarias num posto normal), e ainda a comparação dos carregamentos fora de casa com carregar a mesma energia em casa (⚙️ Casa e perdas).</p>
<div id="xlgl"></div>
<h4>🏠 Carregamento em casa</h4><p class="xlgh"><label>Data <input type="datetime-local" id="xlgcd"></label> <label>kWh <input type="number" id="xlgck" min="0" step="0.1" inputmode="decimal"></label> <label>Custo € <input type="number" id="xlgcc" min="0" step="0.01" inputmode="decimal" placeholder="kWh × preço de casa"></label> <button type="button" id="xlgcs" class="go">Registar</button></p>
<p><button type="button" id="xlge" class="cl">⬇️ Exportar CSV</button> <label class="cl xlgil">⬆️ Importar CSV <input type="file" id="xlgi" accept=".csv,text/csv" hidden></label></p></div></details>
<div id="xmc" hidden role="dialog" aria-label="Modo carro"><div class="xmch"><b>🚗 Modo carro</b><span id="xmcs"></span><button type="button" id="xmcx" aria-label="Sair do modo carro">✕</button></div><div id="xmcl"></div><p class="xmcm">Não mexas no telemóvel a conduzir: pede a quem vai contigo ou para o carro.</p></div><!--/xlg-->
"""
X_MCB = """<!--xmcb--><button type="button" id="xmcb" class="xmcbt">🚗 Modo carro</button><!--/xmcb-->"""
X_PWA = """<!--xpwa--><link rel="manifest" href="manifest.webmanifest"><meta name="theme-color" content="#1f6feb"><link rel="apple-touch-icon" href="icon-192.png"><meta name="apple-mobile-web-app-capable" content="yes"><!--/xpwa-->"""
X_NOTA = """<!--xn-->Potência: AC até 22 kW, DC rápido até 149 kW e DC ultra a partir de 150 kW, vistos conector a conector; com preço máximo, só conta um conector desse tipo abaixo desse preço. Custo estimado (⚡): simula a carga entre as percentagens escolhidas com a curva de carga típica do carro, limitada pela potência de cada ficha, e soma as perdas (por velocidade, editáveis em ⚙️), a taxa de ativação e o custo por minuto; no posto podes escolher a ficha e comparar com carregar em casa. Nas rotas, "Mais barato no total" escolhe as paragens com o custo total mais baixo (energia, ativação, minutos e o valor do teu tempo, descontando a energia que sobra à chegada a preço de casa). ⚠️ marca postos fora de serviço ou com preço muito acima do habitual do operador ou da recolha anterior. É uma estimativa. Favoritos, rotas guardadas e filtros ficam só neste browser. A localização (◎ no mapa) só é usada no teu aparelho para ordenar os postos pela distância em linha reta. <!--/xn-->"""
X_CSS = """<style id="xcss">#op,#kw{display:none!important}
.xk{display:inline-flex;flex-wrap:wrap;gap:6px}.xkc,.xfav,.xop summary{display:inline-flex;align-items:center;gap:6px;min-height:44px;padding:0 12px;border:1.5px solid var(--bd);border-radius:22px;background:var(--bg);color:var(--ink);font:inherit;font-size:14px;cursor:pointer}
.xkc small,.xop small{color:var(--mute);font-size:12px}.xkc[aria-pressed=true],.xfav[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}.xkc[aria-pressed=true] small{color:inherit;opacity:.75}
.xop{position:relative}.xop summary{list-style:none;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:flex}.xop summary::-webkit-details-marker{display:none}.xop summary::after{content:"▾";margin-left:auto}
.xopp{position:absolute;z-index:1200;top:48px;left:0;width:min(320px,90vw);max-height:60vh;display:flex;flex-direction:column;gap:6px;padding:10px;background:var(--bg);border:1.5px solid var(--bd);border-radius:12px;box-shadow:0 8px 24px #0003}
.xopp input[type=search]{width:100%}.xopb{display:flex;gap:6px}.xopb button{flex:1;min-height:36px;font:inherit;font-size:14px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--ink);cursor:pointer}
.xopl{overflow-y:auto}.xopl label{display:flex;align-items:center;gap:8px;padding:6px 2px;border-bottom:1px solid var(--line);font-size:14px;cursor:pointer}.xopl label[hidden]{display:none}.xopl input{width:18px;height:18px;accent-color:var(--p);flex:none}.xopl span{flex:1}
.xcf{display:inline-flex;align-items:center;gap:6px;font-size:14px;min-height:44px}.xcf select{min-height:40px}.xcf input{width:4.2em;min-height:40px}
.pr small.xli{display:block;font-weight:600;font-size:12px;color:var(--mute)}.xst{color:#e09400;margin-right:4px}
.xp{margin:0 0 8px}.xc{margin:0 0 8px;padding:8px;border:1px solid var(--line);border-radius:10px;background:var(--card)}.xc small{color:var(--mute)}
.xcl label{display:grid;grid-template-columns:18px 1fr auto;gap:6px;align-items:center;padding:4px 0;font-size:13px;cursor:pointer}.xcl label.xno{opacity:.5}.xcl b{white-space:nowrap}.xcd{font-size:12px;margin-top:4px}
.xhs{font-size:12px;margin:0 0 8px}.xhs svg{display:block;margin:2px 0}.xhs text{font-size:10px;fill:var(--mute)}.xga line{stroke:var(--line);stroke-dasharray:3 3}.xgl{fill:none;stroke:var(--p);stroke-width:2}.xgd circle{fill:var(--p)}
.xd{font-size:12px;color:var(--mute);margin:0 0 6px}.xfb{width:100%;min-height:40px;margin:0 0 8px;font:inherit;font-size:14px;font-weight:600;border:1.5px solid #e09400;border-radius:8px;background:var(--bg);color:var(--ink);cursor:pointer}.xfb[aria-pressed=true]{background:#e09400;color:#fff}
.xgeo{width:34px;height:34px;display:grid;place-items:center;font-size:20px;line-height:1;border:2px solid rgba(0,0,0,.2);border-radius:6px;background:var(--bg);color:#0b57d0;cursor:pointer;background-clip:padding-box}.xgeo.busy span{animation:xsp 1s linear infinite}@keyframes xsp{to{transform:rotate(360deg)}}
.xtoast{position:absolute;left:50%;bottom:24px;transform:translateX(-50%);z-index:900;max-width:min(420px,90%);padding:10px 14px;border-radius:10px;background:var(--ink);color:var(--bg);font-size:14px;box-shadow:0 4px 14px #0004}.xtoast[hidden]{display:none}
.xrt{display:inline-flex;gap:6px;flex-wrap:wrap}.xrt select{min-height:44px;max-width:280px}
#xord{width:auto}header #tm{margin-left:0!important}.xlgm{border-bottom:1px solid var(--line)}.xlgm>summary{cursor:pointer;padding:8px 0;font-size:15px}.xlgm .xlgu{margin-bottom:8px}.xlgu button[data-ed]{margin-left:10px}.xlgu .xdel{color:#cf222e;font-weight:700}.xlge{display:flex!important;flex-wrap:wrap;gap:8px;align-items:center;background:var(--card);padding:8px!important;border-radius:8px}.xlge input{min-height:38px;font:inherit;font-size:14px}.xlge input[type=number]{width:6em}.xlge input[type=text]{width:12em}.xlge .go,.xlge .cl{all:revert;min-height:38px;padding:0 14px;font:inherit;border-radius:8px;cursor:pointer}.xlge .go{background:var(--p);color:#fff;border:0}.xtw{overflow-x:auto}.xtw th{font-size:12px;vertical-align:bottom}.xtw th small{font-weight:400;color:var(--mute)}.xtw td,.xtw th{white-space:nowrap;padding:6px 8px}#xref{width:5.5em}.xin>summary{display:none!important}.xnav{display:flex;gap:6px;padding:0 max(3vw,14px) 8px;overflow-x:auto;scrollbar-width:thin}.xnav button{flex:none;min-height:44px;padding:0 14px;border:1.5px solid var(--bd);border-radius:22px;background:var(--bg);color:var(--ink);font:inherit;font-size:15px;font-weight:600;cursor:pointer;white-space:nowrap}.xnav button[aria-expanded=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}.xbadge{display:inline-grid;place-items:center;min-width:20px;height:20px;padding:0 5px;margin-left:4px;border-radius:10px;background:var(--p);color:#fff;font-size:12px}.xbadge[hidden]{display:none}.xq{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:0 max(3vw,14px) 10px}.xarea{padding:0 max(3vw,14px)}.xarea>details.rt{padding:0 0 12px}.xarea>details.rt[hidden],.xpanel[hidden]{display:none}.xpanel{display:flex;flex-wrap:wrap;gap:10px 22px;padding:12px 14px;margin-bottom:12px;border:1px solid var(--line);border-radius:14px;background:var(--card)}.xg{display:flex;flex-direction:column;gap:6px;min-width:0}.xgt{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--mute)}.xgb{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.xgh{flex-basis:100%;margin:0;font-size:13px;color:var(--mute)}.xin>.xopp{position:static;box-shadow:none;width:auto;max-height:none;border:0;padding:0;background:none}.xarea .xalb{margin-top:0}#xarea details.rt>.rtf{margin-top:0}.xvf{display:flex;flex-direction:column;gap:2px;margin-top:4px}.xvf i{font-style:normal}.xsA{color:#1a7f37;font-weight:700}.xsC{color:#9a6700}.xsO{color:#cf222e}.xoc{font-size:12px;margin:0 0 8px}.xoc table{border-collapse:separate;border-spacing:2px;margin:3px 0;width:100%}.xoc th{font-weight:600;font-size:10px;color:var(--mute);text-align:center}.xoc tr th:first-child{text-align:left;white-space:nowrap}.xoc td{text-align:center;color:#fff;font-size:10px;font-weight:700;border-radius:3px;padding:2px 0}.xoc td.xna{background:var(--line);color:var(--mute)}.xoc td.xnow{outline:2px solid var(--ink)}.xlgb{width:100%;min-height:40px;margin:0 0 8px;font:inherit;font-size:14px;font-weight:600;border:1.5px solid var(--p);border-radius:8px;background:var(--bg);color:var(--ink);cursor:pointer}.xlg{display:flex;flex-direction:column;gap:5px;margin:0 0 8px;padding:8px;border:1px solid var(--line);border-radius:10px;background:var(--card);font-size:13px}.xlg[hidden]{display:none}.xlg label{display:flex;justify-content:space-between;align-items:center;gap:6px}.xlg input,.xlg select{min-height:34px;font:inherit;font-size:14px;max-width:60%}.xlg small{color:var(--mute)}.xlg .go{min-height:40px;border:0;border-radius:8px;background:var(--p);color:#fff;font:inherit;font-weight:700;cursor:pointer}.xlgu{list-style:none;margin:0;padding:0}.xlgu li{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 10px;padding:6px 0;border-bottom:1px solid var(--line)}.xlgu button{all:unset;cursor:pointer;margin-left:8px;color:var(--mute)}.xlgh{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.xlgh input{min-height:40px;font:inherit;font-size:15px}.xlgh input[type=number]{width:6.5em}.xlgil{display:inline-flex;align-items:center;cursor:pointer}.xalb .go{min-height:44px;padding:0 18px;font:inherit;font-weight:700;border:0;border-radius:10px;background:var(--p);color:#fff;cursor:pointer}.xalb .cl{min-height:44px;padding:0 14px;font:inherit;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.xmcbt{min-height:44px;padding:0 14px;border:0;border-radius:22px;background:var(--p);color:#fff;font:inherit;font-weight:700;cursor:pointer;margin-left:auto}#xmc{position:fixed;inset:0;z-index:5000;background:#0b0d12;color:#fff;overflow-y:auto;padding:14px;font-size:20px}#xmc[hidden]{display:none}.xmcon{overflow:hidden}.xmch{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.xmch b{font-size:26px}.xmch span{color:#9aa4b2;font-size:15px;flex:1}.xmch button{width:56px;height:56px;border-radius:50%;border:2px solid #9aa4b2;background:none;color:#fff;font-size:26px;cursor:pointer}.xmcc{margin:14px 0;padding:14px;border-radius:16px;background:#151b24}.xmcn{display:flex;justify-content:space-between;gap:10px;align-items:baseline;font-size:24px;font-weight:700}.xmcn span{overflow:hidden;text-overflow:ellipsis}.xmcn b{font-size:34px;color:#58a6ff;white-space:nowrap}.xmcn small{font-size:16px;color:#9aa4b2}.xmci{color:#c9d1d9;font-size:17px;margin:6px 0}.xmcv{font-size:18px;min-height:1.2em}.xok{color:#3fb950}.xko{color:#f85149}.xmcg{display:block;margin-top:10px;padding:16px;border-radius:12px;background:#1f6feb;color:#fff;text-align:center;font-size:24px;font-weight:800;text-decoration:none}.xmcm{color:#9aa4b2;font-size:16px}.xfav[hidden]{display:none}.xcfp .xopp{width:min(340px,92vw)}.xcfp label{display:flex;align-items:center;justify-content:space-between;gap:6px;font-size:14px}.xcfp input{width:5.5em;min-height:36px}.xcfp small{color:var(--mute)}#xll{display:flex;flex-direction:column;gap:4px}#xlr{min-height:36px;font:inherit;font-size:14px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--ink);cursor:pointer}
.xcasa .xmais{color:#cf222e}.xcasa .xmenos{color:#1a7f37}.xav{margin:0 0 8px;padding:6px 8px;border-radius:8px;background:#fff4d6;color:#5c3d00;font-size:12px;font-weight:600}.xwr{margin-right:4px}.xrs2{margin-top:6px}
.xalb{margin-top:10px;font-size:14px;max-width:900px}.xalb table{border-collapse:collapse;width:100%}.xalb td,.xalb th{padding:6px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}.xalb input[type=number]{width:5.5em;min-height:40px}.xalb input[type=checkbox]{width:20px;height:20px;accent-color:var(--p)}.xalb textarea{width:100%;font:12px monospace}.xalh{color:var(--mute);font-size:13px}.leaflet-popup-content{max-height:min(70vh,560px);overflow-y:auto;overscroll-behavior:contain}
</style>"""
X_JS = r"""/*xt*/
const X=(()=>{
const SK='ev-x1',CL={ac:'AC até 22 kW',dc:'DC rápido até 149 kW',hp:'DC ultra 150 kW+'};
const LD={ford:[15,10,9,6,8],kia:[15,12,12,6,8],out:[15,10,9,6,8]},LB=['até 3,7 kW (tomada)','AC até 11 kW','AC até 22 kW','DC até 50 kW','DC acima de 50 kW'];
const S={ops:null,kc:{ac:true,dc:true,hp:true},fav:[],fo:false,ord:'p',car:'',sa:20,sb:80,rts:[],hp:0.15,hk:7.4,loss:{},pm:'c',tv:10,al:{}};
try{const v=JSON.parse(localStorage.getItem(SK)||'{}');if(v&&typeof v==='object')Object.assign(S,v)}catch(e){}
if(!S.kc||typeof S.kc!=='object')S.kc={ac:true,dc:true,hp:true};
['fav','rts'].forEach(k=>{if(!Array.isArray(S[k]))S[k]=[]});
['loss','al'].forEach(k=>{if(!S[k]||typeof S[k]!=='object')S[k]={}});
for(const k in LD)if(!Array.isArray(S.loss[k])||S.loss[k].length!==5)S.loss[k]=LD[k].slice();
const sv=()=>{S.fav=[...FAV];S.ops=OPS?[...OPS]:null;S.ts=Date.now();try{localStorage.setItem(SK,JSON.stringify(S))}catch(e){}syPush()};
const key=r=>r[0]+'|'+r[1]+'|'+r[2];
let FAV=new Set(S.fav),OPS=Array.isArray(S.ops)?new Set(S.ops):null,ME=null,H=null,H0='',KM=new Map(),fitNx=false,meL=null,GB=null;
// ---- carros: curva de carga DC (% bateria -> kW que o carro aceita), carregador AC de bordo, fichas
const XV={
 ford:{n:'Ford Explorer EV (77 kWh)',kwh:77,ac:11,pl:['T2','CCS'],dc:[[0,110],[10,130],[20,135],[30,128],[40,112],[50,98],[60,86],[70,72],[80,52],[90,30],[100,12]]},
 kia:{n:'Kia e-Niro 2019 (64 kWh)',kwh:64,ac:7.2,pl:['T2','CCS'],dc:[[0,70],[10,75],[43,77],[56,72],[58,57],[72,55],[74,38],[79,36],[82,26],[90,20],[100,6]]},
 out:{n:'Outro carro (60 kWh, até 100 kW)',kwh:60,ac:11,pl:null,dc:[[0,90],[20,100],[50,90],[70,65],[80,48],[90,28],[100,10]]}
};
const carK=()=>XV[S.car]?S.car:(XV[($('rcar')||{}).value]?$('rcar').value:'ford');
const curva=(c,s)=>{for(let i=1;i<c.length;i++){if(s<=c[i][0]){const [a,pa]=c[i-1],[b,pb]=c[i];return pa+(pb-pa)*(s-a)/(b-a)}}return c[c.length-1][1]};
const DCS=new Set(['CCS','CHAdeMO','CCS1']);
// ---- conectores do posto (indice 17); sem eles, um conector aproximado a partir da potencia maxima
function conns(r){
  const d=1-disc(r);
  if(Array.isArray(r[17])&&r[17].length)return r[17].map(c=>({f:c[0]||'?',kw:+c[1]||0,p:c[2]==null?null:c[2]*d,fee:+c[3]||0,mn:+c[4]||0,n:c[5]||1}));
  // sem dados por conector: um conector por cada potência conhecida (as baratas ao preço mais baixo; a máxima, se não for barata, ao preço mais alto)
  const pc=[...new Set(String(r[6]||'').split(';').map(Number).filter(v=>v>0))],mx=+r[5]||0,L_=[];
  pc.sort((a,b)=>b-a).forEach(kw=>L_.push({f:kw>22?'DC':'AC',kw,p:ep(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1}));
  if(mx&&!pc.includes(mx))L_.unshift({f:mx>22?'DC':'AC',kw:mx,p:pc.length&&r[8]!=null?r[8]*d:ep(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1});
  if(!L_.length)L_.push({f:'AC',kw:0,p:ep(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1});
  if(mx>22&&!L_.some(c=>c.f==='AC'))L_.push({f:'AC',kw:22,p:r[8]!=null?r[8]*d:ep(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1,su:1});
  return L_;
}
const isDC=c=>DCS.has(c.f)||c.f==='DC'||(c.f!=='T2'&&c.f!=='AC'&&c.kw>22);
const cls=c=>!c.kw&&!DCS.has(c.f)?null:!isDC(c)?'ac':c.kw>=150?'hp':'dc';
const serve=(c,V)=>!V.pl||c.f==='AC'||c.f==='DC'||V.pl.includes(c.f);
// simula a carga de sa% a sb% com a curva do carro limitada pela potencia do conector
const lossP=(ck,dc,pw)=>{const l=S.loss[ck]||LD.ford;return (dc?(pw<=50?l[3]:l[4]):(pw<=3.7?l[0]:pw<=11?l[1]:l[2]))/100};
// energia tirada da rede (com perdas, que dependem da velocidade) e horas, de a% a b%
function carga(ck,dc,kwMax,a,b){const V=XV[ck];let h=0,E=0;
  for(let s=a;s<b;s+=1){const ds=Math.min(1,b-s),e=V.kwh*ds/100,pc=dc?curva(V.dc,s+ds/2):V.ac,pw=Math.max(1,Math.min(pc,kwMax||(dc?50:11))),ei=e*(1+lossP(ck,dc,pw));h+=ei/pw;E+=ei}
  return {E,h}}
function sim(c,V,a,b,ck){
  if(c.p==null)return null;ck=ck||carK();
  if(a==null){a=Math.max(0,Math.min(99,S.sa));b=Math.max(a+1,Math.min(100,S.sb))}
  const {E,h}=carga(ck,isDC(c),c.kw,a,b),en=E*c.p,tm=c.mn*h*60;
  return {kwh:E,h,en,fee:c.fee,tm,tot:en+c.fee+tm,kw:E/h};
}
const casa=(ck,a,b)=>{const {E,h}=carga(ck,false,S.hk,a,b);return {kwh:E,h,tot:E*S.hp}};
function melhor(r){const V=XV[carK()];let best=null;
  conns(r).forEach((c,j)=>{if(!serve(c,V))return;const s=sim(c,V);if(s&&(!best||s.tot<best.s.tot-1e-9||(Math.abs(s.tot-best.s.tot)<1e-9&&s.h<best.s.h)))best={c,s,j}});return best}
let CT='',CC=[];
function custo(r,i){const t=carK()+'|'+S.sa+'|'+S.sb+'|'+st.sub.pd+st.sub.io;if(t!==CT){CT=t;CC=[]}if(i==null)return melhor(r);return CC[i]!==undefined?CC[i]:(CC[i]=melhor(r))}
// ---- filtros
const allK=()=>S.kc.ac&&S.kc.dc&&S.kc.hp;
const kwOk=r=>{if(allK())return true;const lim=st.mx<MXA?st.mx+1e-9:Infinity;return conns(r).some(c=>{const k=cls(c);return k&&S.kc[k]&&(lim===Infinity||(c.p!=null&&c.p<=lim))})};
const opOk=r=>!OPS||OPS.has(r[4]);
const favOk=r=>!S.fo||FAV.has(key(r));
const hav=(a,b,c,d)=>{const t=Math.PI/180,x=Math.sin((c-a)*t/2),y=Math.sin((d-b)*t/2);return 12742*Math.asin(Math.sqrt(x*x+Math.cos(a*t)*Math.cos(c*t)*y*y))};
const dist=r=>ME?hav(ME.lat,ME.lon,r[12],r[13]):null;
const cmp=(x,y)=>{if(S.ord==='d'&&ME)return dist(x[0])-dist(y[0]);if(S.ord==='c'){const a=custo(x[0],x[1]),b=custo(y[0],y[1]);return (a?a.s.tot:1e9)-(b?b.s.tot:1e9)}return 0};
const fk=v=>v<1?Math.round(v*1000)+' m':v.toLocaleString('pt-PT',{maximumFractionDigits:v<10?1:0})+' km';
const fmin=h=>{const m=Math.round(h*60);return m<60?m+' min':Math.floor(m/60)+' h '+String(m%60).padStart(2,'0')};
const li=(r,i)=>{const o=[];if(S.ord==='c'){const b=custo(r,i);o.push(b?'≈ '+eur(b.s.tot):'sem custo')}if(ME)o.push('📍 '+fk(dist(r)));return o.length?'<small class="xli">'+o.join(' · ')+'</small>':''};
const star=r=>(FAV.has(key(r))?'<span class="xst" title="Favorito">★</span>':'')+(r[16]==='O'||(r[15]!=null&&anom(r))?'<span class="xwr" title="Fora de serviço ou preço fora do normal">⚠️</span>':'');
// ---- histórico de preço (historico.csv): degraus com o preço mais baixo de tabela
const pf=v=>v===''||v==null?null:parseFloat(String(v).replace(',','.'));
const csvl=l=>{const o=[];let c='',q=false;for(let i=0;i<l.length;i++){const ch=l[i];if(q){if(ch==='"'){if(l[i+1]==='"'){c+='"';i++}else q=false}else c+=ch}else if(ch==='"')q=true;else if(ch===';'){o.push(c);c=''}else c+=ch}o.push(c);return o};
const dd=d=>d.slice(8,10)+'/'+d.slice(5,7);
const tms=d=>Date.parse(d+'T12:00:00Z');
function hist(r){
  if(!H)return '<div class="xhs">Histórico de preço: a carregar…</div>';
  const ev=H.get(key(r))||[];
  if(!ev.length)return H0?`<div class="xhs">Sem mudanças de preço registadas desde ${dd(H0)} <small>(só se registam postos abaixo de 0,36 €/kWh)</small></div>`:'';
  const hoje=new Date().toISOString().slice(0,10),pts=[];
  const e0=ev[0];if(e0[1]!=='novo'&&e0[2]!=null)pts.push([tms(e0[0])-864e5,e0[2]]);
  ev.forEach(e=>pts.push([tms(e[0]),e[3]]));
  pts.push([Math.max(tms(hoje),pts[pts.length-1][0]+36e5),r[7]==null?null:r[7]]);
  const vs=pts.map(p=>p[1]).filter(v=>v!=null);if(!vs.length)return '';
  let lo=Math.min(...vs),hi=Math.max(...vs);if(hi-lo<0.02){lo-=0.01;hi+=0.01}
  const W=268,Hh=78,l=40,rt=6,tp=8,bt=18,x0=pts[0][0],x1=pts[pts.length-1][0];
  const X_=t=>l+(W-l-rt)*(t-x0)/((x1-x0)||1),Y_=v=>tp+(Hh-tp-bt)*(1-(v-lo)/(hi-lo));
  let d='',pv=null;
  for(let k=0;k<pts.length;k++){const [t,v]=pts[k];if(v==null){pv=null;continue}
    if(pv==null)d+=`M${X_(t).toFixed(1)} ${Y_(v).toFixed(1)}`;else d+=`H${X_(t).toFixed(1)}V${Y_(v).toFixed(1)}`;pv=v;
    if(k<pts.length-1&&pts[k+1][1]==null)d+=`H${X_(pts[k+1][0]).toFixed(1)}`}
  const dots=pts.slice(0,-1).filter(p=>p[1]!=null).map(p=>`<circle cx="${X_(p[0]).toFixed(1)}" cy="${Y_(p[1]).toFixed(1)}" r="2.6"/>`).join('');
  const e2=v=>v==null?'sem preço':v.toFixed(2).replace('.',',');
  const ult=ev.slice(-3).reverse().map(e=>`${dd(e[0])}: ${e[1]==='novo'?'novo, ':e[1]==='saiu'?'saiu do mapa':e2(e[2])+' → '}${e[1]==='saiu'?'':e2(e[3])}`).join(' · ');
  return `<div class="xhs"><b>Histórico do preço mais baixo</b> <small>(tabela, €/kWh)</small>
<svg viewBox="0 0 ${W} ${Hh}" width="100%" role="img" aria-label="Gráfico do histórico de preço"><g class="xga"><line x1="${l}" x2="${W-rt}" y1="${Y_(hi)}" y2="${Y_(hi)}"/><line x1="${l}" x2="${W-rt}" y1="${Y_(lo)}" y2="${Y_(lo)}"/></g>
<text x="${l-4}" y="${Y_(hi)+4}" text-anchor="end">${e2(hi)}</text><text x="${l-4}" y="${Y_(lo)+4}" text-anchor="end">${e2(lo)}</text>
<text x="${l}" y="${Hh-4}">${new Date(x0).toISOString().slice(8,10)}/${new Date(x0).toISOString().slice(5,7)}</text><text x="${W-rt}" y="${Hh-4}" text-anchor="end">hoje</text>
<path d="${d}" class="xgl"/><g class="xgd">${dots}</g></svg><small>${esc(ult)}</small></div>`;
}
// ---- custo no popup, com escolha da ficha
function custoHtml(r,sel){
  const V=XV[carK()],cs=conns(r);
  if(!cs.some(c=>c.p!=null))return '';
  const b=melhor(r);if(sel==null)sel=b?b.j:-1;
  const k=esc(key(r));
  let h=`<div class="xc" data-k="${k}"><b>⚡ Carregar de ${S.sa} % a ${S.sb} %</b> <small>${esc(V.n)}</small><div class="xcl">`;
  cs.forEach((c,j)=>{const s=serve(c,V)?sim(c,V):null,ok=serve(c,V);
    h+=`<label class="${ok?'':'xno'}"><input type="radio" name="xc${k.length}_${Math.round(r[12]*1e5)}" value="${j}" ${j===sel?'checked':''} ${s?'':'disabled'}>`+
      `<span>${esc(c.f)} ${c.kw?c.kw+' kW':''}${c.n>1?' ×'+c.n:''} · ${c.p==null?'sem preço':eur(c.p)+'/kWh'}${c.fee?' + '+eur(c.fee):''}${c.mn?' + '+eur(c.mn,3)+'/min':''}</span>`+
      `<b>${!ok?'não serve':s?'≈ '+eur(s.tot):'—'}</b></label>`});
  h+='</div>';
  const c=cs[sel],s=c&&serve(c,V)?sim(c,V):null;
  if(s){h+=`<div class="xcd">${esc(c.f)} ${c.kw?c.kw+' kW':''}: ~${s.kwh.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh pagos (com perdas), ~${fmin(s.h)} a ~${Math.round(s.kw)} kW de média · energia ${eur(s.en)}${s.fee?' + ativação '+eur(s.fee):''}${s.tm?' + tempo '+eur(s.tm):''} = <b>${eur(s.tot)}</b></div>`;
    const a=Math.max(0,Math.min(99,S.sa)),cs_=casa(carK(),a,Math.max(a+1,Math.min(100,S.sb))),df=s.tot-cs_.tot;
    const hk=Math.min(S.hk,XV[carK()].ac),lh=Math.round(lossP(carK(),false,hk)*100);
    h+=`<div class="xcd xcasa">🏠 Em casa (${eur(S.hp,3)}/kWh, tomada de ${String(S.hk).replace('.',',')} kW${hk<S.hk?', o carro só aceita '+String(hk).replace('.',',')+' kW':''}): ~${cs_.kwh.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh com ${lh} % de perdas, ~${fmin(cs_.h)} a carregar · ≈ ${eur(cs_.tot)} · <b class="${df>0.005?'xmais':'xmenos'}">${Math.abs(df)<0.005?'custa o mesmo':df>0?'aqui pagas mais '+eur(df):'aqui poupas '+eur(-df)}</b></div>`}
  if(cs[0]&&cs[0].ap)h+='<div class="xcd"><small>Fichas e preços por conector aparecem depois da próxima recolha diária; por agora a estimativa usa o preço mais baixo e a potência do posto.</small></div>';
  return h+'</div>';
}
function pop(r){
  const f=FAV.has(key(r)),d=dist(r);
  return `<div class="xp">${aviso(r)}${custoHtml(r)}${d!=null?`<div class="xd">📍 A ${fk(d)} de ti (em linha reta)</div>`:''}<div class="xocw" data-k="${esc(key(r))}">${ocHtml(r)}</div><div class="xh" data-k="${esc(key(r))}">${hist(r)}</div>`+
    `<button type="button" class="xfb" data-k="${esc(key(r))}" aria-pressed="${f}">${f?'★ Nos favoritos (tocar para tirar)':'☆ Guardar nos favoritos'}</button><button type="button" class="xlgb">🔌 Registar carregamento</button>${regForm(r)}</div>`;
}
// ---- localizacao
function toast(t){let el=document.querySelector('.xtoast');if(!el){el=document.createElement('div');el.className='xtoast';el.setAttribute('role','status');$('map').parentNode.appendChild(el)}el.textContent=t;el.hidden=false;clearTimeout(el._t);el._t=setTimeout(()=>el.hidden=true,6000)}
function drawMe(){if(!meL){map.createPane('xme').style.zIndex=450;meL=L.layerGroup().addTo(map)}meL.clearLayers();const rr=L.svg({pane:'xme'});
  if(ME.acc&&ME.acc<5000)L.circle([ME.lat,ME.lon],{radius:ME.acc,renderer:rr,color:'#0b57d0',weight:1,fillOpacity:.08,interactive:false}).addTo(meL);
  L.circleMarker([ME.lat,ME.lon],{radius:8,renderer:rr,color:'#fff',weight:3,fillColor:'#0b57d0',fillOpacity:1,interactive:false}).addTo(meL)}
function locate(center){
  if(!navigator.geolocation){toast('Este browser não dá a localização.');return}
  GB&&GB.classList.add('busy');toast('A obter a tua localização…');
  navigator.geolocation.getCurrentPosition(p=>{GB&&GB.classList.remove('busy');
    ME={lat:p.coords.latitude,lon:p.coords.longitude,acc:p.coords.accuracy};drawMe();
    if(center)map.setView([ME.lat,ME.lon],Math.max(map.getZoom(),12));
    S.ord='d';$('xord').value='d';sv();st.shown=60;render();$('ls').parentNode.scrollTop=0;
    const b=cur[0];toast(b?'Lista ordenada pelos mais perto de ti. O primeiro está a '+fk(dist(b[0]))+'.':'Nenhum posto com estes filtros.')},
   err=>{GB&&GB.classList.remove('busy');toast(err&&err.code===1?'Sem autorização para a localização: ativa-a para este site nas definições do browser.':'Não foi possível obter a localização agora. Tenta outra vez.')},
   {enableHighAccuracy:true,timeout:15000,maximumAge:60000});
}
// ---- operadores
function opSum(){const n=$('xops');if(!n)return;n.textContent='Operadores: '+(!OPS?'todos':OPS.size===0?'nenhum':OPS.size===1?[...OPS][0]:OPS.size+' escolhidos')}
function opFill(){const cnt=new Map();P.forEach(r=>cnt.set(r[4],(cnt.get(r[4])||0)+1));
  const ops=[...cnt.keys()].sort((a,b)=>a.localeCompare(b,'pt'));
  if(OPS){OPS=new Set([...OPS].filter(o=>cnt.has(o)));if(OPS.size===ops.length)OPS=null}
  $('xopl').innerHTML=ops.map(o=>`<label><input type="checkbox" value="${esc(o)}" ${!OPS||OPS.has(o)?'checked':''}><span>${esc(o||'(sem nome)')}</span><small>${cnt.get(o)}</small></label>`).join('');opSum()}
function opRead(){const bx=[...$('xopl').querySelectorAll('input')],on=bx.filter(b=>b.checked).map(b=>b.value);OPS=on.length===bx.length?null:new Set(on);opSum();sv();fitNx=!!OPS&&OPS.size>0;st.shown=60;render(true)}
// ---- rotas guardadas
function rtFill(){$('xrs').innerHTML=`<option value="">${S.rts.length?'Rotas guardadas ('+S.rts.length+')':'Sem rotas guardadas'}</option>`+S.rts.map((r,k)=>`<option value="${k}">${esc(r.n)}</option>`).join('');$('xrdl').hidden=true}
function kSync(){document.querySelectorAll('.xkc').forEach(b=>{b.setAttribute('aria-pressed',!!S.kc[b.dataset.k])})}
function favSync(){$('xfav').setAttribute('aria-pressed',S.fo);$('xfn').textContent=FAV.size}
function init(){
  try{layout()}catch(e){console.error(e)}
  // migrar os filtros antigos (um operador / potencia minima)
  if(st.op){OPS=new Set([st.op]);st.op=''}
  if(st.kw){S.kc=st.kw<0?{ac:true,dc:false,hp:false}:{ac:false,dc:true,hp:true};st.kw=0}
  if(!XV[S.car])S.car=XV[($('rcar')||{}).value]?$('rcar').value:'ford';
  P.forEach(r=>KM.set(key(r),r));
  const kc={ac:0,dc:0,hp:0};P.forEach(r=>{const s=new Set(conns(r).map(cls));for(const k in kc)if(s.has(k))kc[k]++});
  document.querySelectorAll('.xkc').forEach(b=>{b.innerHTML=esc(CL[b.dataset.k])+' <small>'+kc[b.dataset.k].toLocaleString('pt-PT')+'</small>'});
  kSync();favSync();opFill();rtFill();
  $('xpm').value=S.pm;$('xtv').value=S.tv;
  $('xord').value=S.ord==='d'?'p':S.ord;if(S.ord==='d')S.ord='p';
  $('xcar').value=S.car;$('xsa').value=S.sa;$('xsb').value=S.sb;cfgFill();alFill();logFill();sySync();syPull();
  const GC=L.Control.extend({options:{position:'topleft'},onAdd(){const b=L.DomUtil.create('button','xgeo');b.type='button';b.title='Mostrar onde estou e ordenar pelos postos mais perto';b.setAttribute('aria-label','Mostrar onde estou');b.innerHTML='<span>◎</span>';L.DomEvent.disableClickPropagation(b);b.addEventListener('click',()=>locate(true));GB=b;return b}});
  new GC().addTo(map);
  fetch('historico.csv',{cache:'no-cache'}).then(x=>x.ok?x.text():'').then(t=>{
    const m=new Map();let d0='';
    t.replace(/^\uFEFF/,'').split(/\r?\n/).slice(1).filter(Boolean).map(csvl).forEach(c=>{if(!/^\d{4}-\d\d-\d\d$/.test(c[0]))return;if(!d0||c[0]<d0)d0=c[0];
      const k=c[2]+'|'+c[3]+'|'+c[4];if(!m.has(k))m.set(k,[]);m.get(k).push([c[0],c[1],pf(c[7]),pf(c[8])])});
    m.forEach(v=>v.sort((a,b)=>a[0]<b[0]?-1:a[0]>b[0]?1:0));H=m;H0=d0;hUpd()}).catch(()=>{H=new Map();hUpd()});
}
function hUpd(){document.querySelectorAll('.xh[data-k]').forEach(el=>{const r=KM.get(el.dataset.k);if(r)el.innerHTML=hist(r)})}
// ---- eventos
document.querySelectorAll('.xkc').forEach(b=>b.addEventListener('click',()=>{S.kc[b.dataset.k]=!S.kc[b.dataset.k];if(!S.kc.ac&&!S.kc.dc&&!S.kc.hp)S.kc={ac:true,dc:true,hp:true};kSync();sv();st.shown=60;render()}));
$('xopl').addEventListener('change',opRead);
$('xopa').addEventListener('click',()=>{$('xopl').querySelectorAll('input').forEach(b=>b.checked=true);opRead()});
$('xopn').addEventListener('click',()=>{$('xopl').querySelectorAll('input').forEach(b=>b.checked=false);opRead()});
$('xopq').addEventListener('input',e=>{const q=norm(e.target.value.trim());$('xopl').querySelectorAll('label').forEach(l=>l.hidden=!!q&&!norm(l.textContent).includes(q))});
document.addEventListener('click',e=>{const d=$('xop');if(d&&d.open&&!d.contains(e.target))d.open=false});
$('xfav').addEventListener('click',()=>{S.fo=!S.fo;favSync();sv();st.shown=60;render();if(S.fo&&cur.length)map.fitBounds(L.latLngBounds(cur.map(([r])=>[r[12],r[13]])).pad(.3),{maxZoom:13})});
$('xord').addEventListener('change',e=>{S.ord=e.target.value;sv();if(S.ord==='d'&&!ME){locate(false);return}st.shown=60;render()});
const cfg=()=>{S.car=$('xcar').value;S.sa=Math.max(0,Math.min(99,parseInt($('xsa').value)||0));S.sb=Math.max(S.sa+1,Math.min(100,parseInt($('xsb').value)||80));sv();if(S.ord==='c'){st.shown=60;render()}else list()};
['xcar','xsa','xsb'].forEach(k=>$(k).addEventListener('change',cfg));
$('xcar').addEventListener('change',cfgFill);
['xhp','xhk'].forEach(k=>$(k).addEventListener('change',cfgRead));$('xll').addEventListener('change',cfgRead);
$('xlr').addEventListener('click',()=>{const ck=$('xcar').value;S.loss[ck]=LD[ck].slice();S.hp=0.15;S.hk=7.4;cfgFill();cfgRead()});
document.addEventListener('click',e=>{const d=$('xcfp');if(d&&d.open&&!d.classList.contains('xin')&&!d.contains(e.target))d.open=false});
$('xpm').addEventListener('change',e=>{S.pm=e.target.value;sv()});
$('xtv').addEventListener('change',e=>{S.tv=Math.max(0,parseFloat(String(e.target.value).replace(',','.'))||0);sv()});
$('xall').addEventListener('change',e=>{const i=e.target,k=i.dataset.ak;if(!k)return;const a=S.al[k]||(S.al[k]={});
  if(i.dataset.f==='l'){const v=parseFloat(String(i.value).replace(',','.'));a.l=isNaN(v)?null:v}else a.o=i.checked;sv()});
$('xalc').addEventListener('click',async()=>{const t=alCsv();try{await navigator.clipboard.writeText(t);$('xalm').textContent='Copiado. Agora cola no alertas.csv do GitHub.'}
  catch(e){$('xalt').hidden=false;$('xalt').value=t;$('xalt').select();$('xalm').textContent='Seleciona o texto abaixo e copia-o.'}});
$('xal').addEventListener('toggle',()=>{if($('xal').open)alFill()});
$('xinst').addEventListener('click',instalar);
map.on('popupopen',()=>{if(!OC)ocLoad().then(ocUpd)});
document.addEventListener('click',e=>{const t=e.target;
  if(t.closest('.xlgb')){const f=t.closest('.xp').querySelector('.xlg');if(f){f.hidden=!f.hidden;if(!f.hidden)f.querySelector('.xlgk').focus()}return}
  if(t.closest('.xlgs')){regSave(t.closest('.xlg'));return}
  if(!$('xlgl').contains(t))return;
  const d=t.closest('button[data-del]');if(d){const s=S.log[+d.dataset.del];if(s&&confirmar(d)){S.log.splice(+d.dataset.del,1);LGE=-1;sv();logFill()}return}
  const ed=t.closest('button[data-ed]');if(ed){LGE=+ed.dataset.ed;logFill();return}
  if(t.closest('button[data-cx]')){LGE=-1;logFill();return}
  const sb=t.closest('button[data-sv]');if(sb){const li=sb.closest('li'),s=S.log[+sb.dataset.sv];if(!s)return;
    const kwh=nf(li.querySelector('.xe-k').value),c=nf(li.querySelector('.xe-c').value);if(!kwh||kwh<=0||c==null){toast('Preenche os kWh e o custo.');return}
    s.d=li.querySelector('.xe-d').value||s.d;s.casa=li.querySelector('.xe-h').checked;const n=li.querySelector('.xe-n').value.trim();s.n=s.casa?'Casa':(n||s.n);s.f=li.querySelector('.xe-f').value.trim();s.kwh=kwh;s.c=c;
    S.log.sort((a,b)=>a.d<b.d?-1:1);LGE=-1;sv();logFill();toast('Registo atualizado.')}});
$('xlgl').addEventListener('toggle',e=>{const d=e.target;if(d.classList&&d.classList.contains('xlgm'))LGO.set(d.dataset.m,d.open)},true);
// apagar pede um segundo toque (sem janelas de confirmação)
function confirmar(b){if(b.dataset.ok){return true}b.dataset.ok=1;b.textContent='Apagar?';b.classList.add('xdel');setTimeout(()=>{if(b.isConnected){delete b.dataset.ok;b.textContent='✕';b.classList.remove('xdel')}},3000);return false}
$('xlgl').addEventListener('change',e=>{if(e.target.id!=='xref')return;const v=nf(e.target.value);if(v!=null&&v>=0){S.ref=v;sv();logFill()}});
$('xlgcs').addEventListener('click',()=>{const kwh=nf($('xlgck').value);if(!kwh||kwh<=0){toast('Indica os kWh do carregamento em casa.');return}
  const c=nf($('xlgcc').value);S.log.push({d:$('xlgcd').value||hojeL(),n:'Casa',casa:true,kwh,c:c==null?kwh*S.hp:c,f:'Casa'});S.log.sort((a,b)=>a.d<b.d?-1:1);sv();logFill();$('xlgck').value='';$('xlgcc').value='';toast('Carregamento em casa registado.')});
$('xlgck').addEventListener('input',()=>{const k=nf($('xlgck').value);$('xlgcc').placeholder=k?(k*S.hp).toFixed(2):''});
$('xlge').addEventListener('click',()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\uFEFF'+logCsv()],{type:'text/csv;charset=utf-8'}));a.download='carregamentos.csv';document.body.appendChild(a);a.click();setTimeout(()=>{URL.revokeObjectURL(a.href);a.remove()},1000)});
$('xlgi').addEventListener('change',async e=>{const f=e.target.files[0];if(!f)return;const n=logImport(await f.text());toast(n+' carregamentos importados.');e.target.value=''});
$('xlgp').addEventListener('toggle',()=>{if($('xlgp').open){$('xlgcd').value=hojeL();logFill()}});
$('xmcb').addEventListener('click',mcOpen);$('xmcx').addEventListener('click',mcClose);
document.addEventListener('click',e=>{const b=e.target.closest('.xfb');if(!b)return;const k=b.dataset.k;if(FAV.has(k))FAV.delete(k);else FAV.add(k);const f=FAV.has(k);
  b.setAttribute('aria-pressed',f);b.textContent=f?'★ Nos favoritos (tocar para tirar)':'☆ Guardar nos favoritos';sv();favSync();alFill();if(S.fo)render();else list()});
document.addEventListener('change',e=>{const i=e.target;if(i.type!=='radio'||!i.closest('.xc'))return;const box=i.closest('.xc'),r=KM.get(box.dataset.k);if(!r)return;
  const tmp=document.createElement('div');tmp.innerHTML=custoHtml(r,+i.value);box.replaceWith(tmp.firstChild)});
$('xrsv').addEventListener('click',()=>{const ro=$('ro').value.trim(),rd=$('rd').value.trim();
  if(!ro||!rd){msg('Escreve a origem e o destino antes de guardar a rota.',1);return}
  const vias=[...document.querySelectorAll('#rvs input')].map(x=>x.value.trim()).filter(Boolean),c=s=>s.length>28?s.slice(0,27)+'…':s;
  const o={n:[ro,...vias,rd].map(c).join(' → '),ro,rd,vias,cfg:{}};['rdv','rcar','rb0','rbm','rbc','rcs'].forEach(k=>o.cfg[k]=$(k).value);
  const k=S.rts.findIndex(x=>x.ro===ro&&x.rd===rd&&JSON.stringify(x.vias)===JSON.stringify(vias));if(k>=0)S.rts.splice(k,1);S.rts.unshift(o);S.rts=S.rts.slice(0,20);sv();rtFill();
  msg('Rota guardada: '+esc(o.n)+'. Para a traçar outra vez, escolhe-a em «Rotas guardadas».')});
$('xrs').addEventListener('change',e=>{const v=e.target.value;if(v===''){$('xrdl').hidden=true;return}const r=S.rts[+v];if(!r)return;
  $('ro').value=r.ro;$('rd').value=r.rd;const box=$('rvs');box.innerHTML='';
  r.vias.forEach(t=>{const n=document.createElement('input');n.className='rvi';n.placeholder='Paragem intermédia (opcional)';n.setAttribute('aria-label','Paragem intermédia');n.autocomplete='off';n.value=t;box.appendChild(n)});vaiaVias();
  Object.entries(r.cfg||{}).forEach(([k,x])=>{if($(k)&&x!=null&&x!=='')$(k).value=x});
  {const c=CAR[$('rcar').value];['rb0','rbm','rbc','rcs'].forEach(k=>$(k).disabled=!c)}RT.dv=+$('rdv').value;$('xrdl').hidden=false;rota()});
$('xrdl').addEventListener('click',()=>{const v=$('xrs').value;if(v==='')return;S.rts.splice(+v,1);sv();rtFill();msg('Rota apagada.')});
// ---- casa e perdas (editáveis por carro)
function cfgFill(){const ck=$('xcar').value||carK();$('xhp').value=S.hp;$('xhk').value=S.hk;$('xlcn').textContent=XV[ck].n;
  $('xll').innerHTML=LB.map((t,k)=>`<label>${t} <input type="number" min="0" max="40" step="0.5" data-l="${k}" value="${S.loss[ck][k]}" inputmode="decimal"> %</label>`).join('')}
function cfgRead(){const ck=$('xcar').value||carK(),n=(v,d)=>{const x=parseFloat(String(v).replace(',','.'));return isNaN(x)?d:x};
  S.hp=Math.max(0,Math.min(2,n($('xhp').value,0.15)));S.hk=Math.max(1,Math.min(22,n($('xhk').value,7.4)));
  $('xll').querySelectorAll('input').forEach(i=>{S.loss[ck][+i.dataset.l]=Math.max(0,Math.min(40,n(i.value,LD.ford[+i.dataset.l])))});
  CT='';sv();if(S.ord==='c'){st.shown=60;render()}else list()}
// ---- preço fora do normal: muito acima do habitual do operador, ou subida grande desde a recolha anterior
let MED=null;
function medianas(){MED=new Map();const g=new Map();P.forEach(r=>{if(r[7]!=null&&r[7]>0){if(!g.has(r[4]))g.set(r[4],[]);g.get(r[4]).push(r[7])}});
  g.forEach((v,k)=>{if(v.length>=5){v.sort((a,b)=>a-b);MED.set(k,v[v.length>>1])}})}
function anom(r){if(!MED)medianas();const p=r[7];if(p==null)return '';
  const a=r[15];if(typeof a==='number'&&a>0&&p>=a*1.25&&p-a>=0.05)return `subiu ${Math.round((p/a-1)*100)} % desde a recolha anterior (era ${eur(a)})`;
  const m=MED.get(r[4]);if(m&&p>=m*1.5&&p-m>=0.15)return `${Math.round((p/m-1)*100)} % acima do habitual da ${r[4]} (${eur(m)}/kWh)`;return ''}
const aviso=r=>{const o=[],x=anom(r);if(r[16]==='O')o.push('⚠️ Posto fora de serviço na última leitura');if(x)o.push('⚠️ Preço fora do normal: '+x);return o.length?`<div class="xav">${o.map(esc).join('<br>')}</div>`:''};
// ---- planeador: paragens que dão o custo total mais baixo (energia + ativação + minutos + valor do tempo − energia que sobra à chegada, a preço de casa)
function pick(total,first,au){
  if(S.pm!=='c')return null;const ck=$('rcar').value,V=XV[ck];if(!V)return null;
  const b0=Math.min(100,Math.max(1,num('rb0',80))),bm=Math.min(60,Math.max(0,num('rbm',10))),bc=Math.min(100,Math.max(bm+10,num('rbc',80)));
  const kp=au/(bc-bm),tv=Math.max(0,S.tv||0),mc=Math.min(15,(bc-bm)/2);// mc: carregar pelo menos isto em cada paragem
  const C=cur.filter(([r,i])=>ep(r)!=null&&r[14]&&RT.off[i]<=RT.dv).map(([r,i])=>{
    const cs=conns(r).filter(c=>serve(c,V)&&c.p!=null).map(c=>{const dc=isDC(c),E=new Float64Array(101),H=new Float64Array(101);
      for(let s=0;s<100;s++){const x=carga(ck,dc,c.kw,s,s+1);E[s+1]=E[s]+x.E;H[s+1]=H[s]+x.h}return {c,E,H}});
    return {r,i,km:RT.at[i],off:RT.off[i],cs}}).filter(x=>x.cs.length).sort((a,b)=>a.km-b.km);
  const at=(A,s)=>{const k=Math.max(0,Math.min(99,Math.floor(s)));return A[k]+(A[k+1]-A[k])*(Math.max(0,Math.min(100,s))-k)};
  const custoEm=(x,soc)=>{let b=null;for(const q of x.cs){const e=at(q.E,bc)-at(q.E,soc),h=at(q.H,bc)-at(q.H,soc),v=q.c.p*e+q.c.fee+(q.c.mn*60+tv)*h+tv*(2*x.off/50+1/6);if(!b||v<b.v)b={v,q,e,h}}return b};
  const sobra=soc=>soc/100*V.kwh*S.hp;
  const N=C.length,best=new Float64Array(N).fill(Infinity),prv=new Int32Array(N).fill(-2),cho=new Array(N);
  for(let j=0;j<N;j++){const x=C[j];
    {const soc=b0-(x.km+x.off)/kp;if(soc>=bm&&soc<=bc-mc){const b=custoEm(x,soc);if(b.v<best[j]){best[j]=b.v;prv[j]=-1;cho[j]=b}}}
    for(let i=j-1;i>=0;i--){const y=C[i];if(x.km-y.km>au)break;if(best[i]===Infinity)continue;const soc=bc-(x.km-y.km+y.off+x.off)/kp;
      if(soc<bm||soc>bc-mc)continue;const b=custoEm(x,soc),v=best[i]+b.v;if(v<best[j]){best[j]=v;prv[j]=i;cho[j]=b}}}
  let fim=-3,fv=Infinity;
  if(total<=first){fim=-1;fv=-sobra(b0-total/kp)}
  for(let i=0;i<N;i++){if(best[i]===Infinity)continue;const soc=bc-(total-C[i].km+C[i].off)/kp;if(soc<bm)continue;const v=best[i]-sobra(soc);if(v<fv-1e-9){fv=v;fim=i}}
  if(fim===-3){let far=0;for(let i=0;i<N;i++)if(best[i]<Infinity)far=Math.max(far,C[i].km);const pos=far||0;return {stops:[],gap:[pos,pos+(far?au:first)]}}
  const stops=[];for(let k=fim;k>=0;k=prv[k]){const x=C[k];stops.unshift({r:x.r,i:x.i,km:x.km,off:x.off,sc:0,xc:cho[k]})}
  return {stops,gap:null};
}
function rsum(stops){
  const ck=$('rcar').value,V=XV[ck];if(!V||!stops.length)return '';
  const bc=Math.min(100,Math.max(10,num('rbc',80)));let tot=0,cas=0,hh=0;const L_=[];
  const tv=Math.max(0,S.tv||0);
  stops.forEach((x,k)=>{const a=Math.max(0,Math.min(99,x.ch==null?20:x.ch));let b=null;
    conns(x.r).forEach(c=>{if(!serve(c,V)||(x.xc&&(x.xc.q.c.f!==c.f||x.xc.q.c.kw!==c.kw||x.xc.q.c.p!==c.p||x.xc.q.c.fee!==c.fee)))return;const s=sim(c,V,a,bc,ck);if(s&&(!b||s.tot+tv*s.h<b.s.tot+tv*b.s.h))b={c,s}});
    if(!b)return;tot+=b.s.tot;hh+=b.s.h;cas+=casa(ck,a,bc).tot;L_.push(`${k+1}: ${esc(b.c.f)} ${b.c.kw||''} kW, ${Math.round(a)}→${bc} %, ~${fmin(b.s.h)}, ≈ ${eur(b.s.tot)}`)});
  if(!L_.length)return '';
  const df=tot-cas;
  return `<div class="xrs2"><b>💶 Custo estimado das paragens: ≈ ${eur(tot)}</b> · ~${fmin(hh)} a carregar · em casa a mesma energia custaria ${eur(cas)} (${df>=0?'pagas mais '+eur(df):'poupas '+eur(-df)})${S.pm==='c'?' · paragens escolhidas pelo custo total':''}<br><small>${L_.join(' · ')}</small></div>`;
}
// ---- alertas dos favoritos (ficheiro alertas.csv no GitHub; o aviso vai pela ntfy)
function alFill(){const ks=[...FAV].filter(k=>KM.has(k));$('xals').textContent=ks.length?`· ${ks.length} favoritos`:'· sem favoritos';
  $('xall').innerHTML=ks.length?'<table><thead><tr><th>Posto</th><th>Agora</th><th>Avisar abaixo de (€/kWh)</th><th>Se avariar</th></tr></thead><tbody>'+ks.map(k=>{const r=KM.get(k),a=S.al[k]||{};
    return `<tr><td><b>${esc(r[0])}</b><br><small>${esc(r[3])} · ${esc(r[4])}</small></td><td>${r[7]==null?'—':eur(r[7])}${r[16]==='O'?' ⚠️':''}</td><td><input type="number" min="0" max="1" step="0.01" inputmode="decimal" data-ak="${esc(k)}" data-f="l" value="${a.l??''}" placeholder="—"></td><td><input type="checkbox" data-ak="${esc(k)}" data-f="o" ${a.o===false?'':'checked'}></td></tr>`}).join('')+'</tbody></table>'
    :'<p>Ainda não tens favoritos. Abre um posto no mapa e toca em ☆ Guardar nos favoritos.</p>'}
function alCsv(){const q=v=>/[;"\n]/.test(v)?'"'+String(v).replace(/"/g,'""')+'"':v;
  return 'nome;morada;codigo_postal;limite;avariado\n'+[...FAV].filter(k=>KM.has(k)).map(k=>{const r=KM.get(k),a=S.al[k]||{};return [r[0],r[1],r[2],a.l==null||a.l===''?'':String(a.l).replace('.',','),a.o===false?'0':'1'].map(q).join(';')}).join('\n')+'\n'}
// ---- app instalável
let BIP=null;
addEventListener('beforeinstallprompt',e=>{e.preventDefault();BIP=e;const b=$('xinst');if(b)b.hidden=false});
function instalar(){if(BIP){BIP.prompt();BIP.userChoice.finally(()=>{BIP=null;$('xinst').hidden=true});return}
  toast(/iphone|ipad/i.test(navigator.userAgent)?'No iPhone: Safari > Partilhar > Adicionar ao ecrã principal.':'Usa o menu do browser > Instalar app (ou Adicionar ao ecrã principal).')}
if('serviceWorker' in navigator&&location.protocol==='https:')navigator.serviceWorker.register('sw.js').catch(()=>{});
addEventListener('offline',()=>toast('Sem rede: estás a ver a última versão guardada. Os favoritos (★) continuam disponíveis.'));
// ---- ao vivo por ficha (função /estado) e ocupação habitual (ocupacao.json, recolhido de 3 em 3 horas)
const ST_PT={AVAILABLE:'livre',CHARGING:'a carregar',OUTOFORDER:'fora de serviço',UNKNOWN:'sem estado'};
function vivo(el,j){if(!el||!j||!Array.isArray(j.fichas)||!j.fichas.length)return;
  const g=new Map();j.fichas.forEach(x=>{const k=(x.f||'?')+(x.kw?' '+x.kw+' kW':'');if(!g.has(k))g.set(k,{});const o=g.get(k);o[x.st]=(o[x.st]||0)+1});
  const d=document.createElement('div');d.className='xvf';
  d.innerHTML=[...g].map(([k,o])=>`<span><b>${esc(k)}</b>: ${Object.entries(o).map(([s,n])=>`<i class="xs${s[0]}">${n} ${ST_PT[s]||esc(s)}</i>`).join(', ')}</span>`).join('');el.appendChild(d)}
let OC=null;
const ocKey=r=>(+r[12]).toFixed(5)+','+(+r[13]).toFixed(5);
const ocLoad=()=>OC?Promise.resolve(OC):fetch('ocupacao.json',{cache:'no-cache'}).then(x=>x.ok?x.json():{}).then(j=>OC=(j&&j.s)||{}).catch(()=>OC={});
function ocVals(r){const s=OC&&OC[ocKey(r)];if(!s)return null;const v=[];for(let k=0;k<16;k++){const n=parseInt(s[2*k],36)||0,b=parseInt(s[2*k+1],36)||0;v.push(n>=2?{n,f:1-b/n}:null)}return v.some(Boolean)?v:null}
const HR=k=>`${(k%8)*3}h–${(k%8)*3+3}h`;
function ocHtml(r){
  if(!OC)return '<div class="xoc"><small>Horas habituais: a carregar…</small></div>';
  const v=ocVals(r);if(!v)return '<div class="xoc"><small>⏰ Ainda sem dados suficientes de ocupação deste posto (junta-se uma leitura a cada 3 horas).</small></div>';
  const now=new Date(),cs=((now.getDay()%6===0)?8:0)+Math.floor(now.getHours()/3);
  const cel=k=>{const o=v[k];if(!o)return `<td class="xna" title="sem dados">·</td>`;const p=Math.round(o.f*100),h=Math.round(o.f*120);
    return `<td style="background:hsl(${h} 65% 45%)" class="${k===cs?'xnow':''}" title="${HR(k)}: livre ${p} % das vezes (${o.n} leituras)">${p}</td>`};
  const row=(t,a)=>`<tr><th>${t}</th>${[0,1,2,3,4,5,6,7].map(k=>cel(a+k)).join('')}</tr>`;
  const melhor=b=>{let m=null;for(let k=b;k<b+8;k++){const o=v[k];if(o&&(!m||o.f>v[m].f))m=k}return m};
  const bU=melhor(0),bF=melhor(8);
  return `<div class="xoc"><b>⏰ Quando costuma estar livre</b> <small>(% das leituras com ficha livre)</small><table><tr><th></th>${[0,3,6,9,12,15,18,21].map(h=>`<th>${h}h</th>`).join('')}</tr>${row('Úteis',0)}${row('Fim sem.',8)}</table>`+
    `<small>Melhor hora para carregar: ${bU!=null?`dias úteis ${HR(bU)} (${Math.round(v[bU].f*100)} %)`:''}${bU!=null&&bF!=null?'; ':''}${bF!=null?`fim de semana ${HR(bF)} (${Math.round(v[bF].f*100)} %)`:''}. O preço da Electroverse é recolhido uma vez por dia e não muda com a hora; vê o histórico abaixo para a tendência.</small></div>`}
function ocUpd(){document.querySelectorAll('.xocw[data-k]').forEach(el=>{const r=KM.get(el.dataset.k);if(r)el.innerHTML=ocHtml(r)})}
// ---- registo de carregamentos
if(!Array.isArray(S.log))S.log=[];
const hojeL=()=>{const d=new Date();d.setMinutes(d.getMinutes()-d.getTimezoneOffset());return d.toISOString().slice(0,16)};
const nf=v=>{const x=parseFloat(String(v).replace(',','.'));return isNaN(x)?null:x};
const lossHome=()=>lossP(carK(),false,S.hk);
// custo em casa da mesma energia na bateria: kWh do carregador sem as perdas dele, com as perdas de casa
const emCasa=s=>s.casa?s.c:s.kwh/(1+(s.dc?lossP(carK(),true,100):lossP(carK(),false,11)))*(1+lossHome())*S.hp;
function regForm(r){const b=melhor(r),cs=conns(r),j=b?b.j:0;
  return `<div class="xlg" hidden data-k="${esc(key(r))}"><b>🔌 Registar carregamento</b>
<label>Data <input type="datetime-local" class="xlgd" value="${hojeL()}"></label>
<label>Ficha <select class="xlgf">${cs.map((c,k)=>`<option value="${k}" ${k===j?'selected':''}>${esc(c.f)} ${c.kw?c.kw+' kW':''}</option>`).join('')}</select></label>
<label>kWh carregados <input type="number" class="xlgk" min="0" step="0.01" inputmode="decimal" value="${b?b.s.kwh.toFixed(1):''}"></label>
<label>Custo total (€) <input type="number" class="xlgc" min="0" step="0.01" inputmode="decimal" value="${b?b.s.tot.toFixed(2):''}"></label>
<small>Vem preenchido com a estimativa: corrige com o que a app ou o carregador mostrar no fim.</small>
<button type="button" class="xlgs go">Guardar</button></div>`}
function regSave(box){const r=KM.get(box.dataset.k);if(!r)return;const kwh=nf(box.querySelector('.xlgk').value),c=nf(box.querySelector('.xlgc').value);
  if(!kwh||kwh<=0||c==null){toast('Preenche os kWh e o custo.');return}
  const cn=conns(r)[+box.querySelector('.xlgf').value]||{};
  S.log.push({d:box.querySelector('.xlgd').value||hojeL(),k:key(r),n:r[0],l:r[3],o:r[4],f:(cn.f||'')+(cn.kw?' '+cn.kw+' kW':''),dc:cn.f?isDC(cn):false,kwh,c});
  S.log.sort((a,b)=>a.d<b.d?-1:1);sv();box.hidden=true;toast(`Carregamento registado: ${kwh.toLocaleString('pt-PT')} kWh, ${eur(c)} (${eur(c/kwh,3)}/kWh).`);logFill()}
function logFill(){const el=$('xlgl');if(!el)return;const L_=S.log;$('xlgs').textContent=L_.length?`· ${L_.length} registos`:'';
  if(!L_.length){el.innerHTML='<p>Ainda sem registos. Abre um posto no mapa e toca em 🔌 Registar carregamento, ou regista um carregamento em casa aqui em baixo.</p>';return}
  const M=new Map();L_.forEach(s=>{const m=s.d.slice(0,7);if(!M.has(m))M.set(m,{nf:0,kf:0,cf:0,h:0,nc:0,kc:0,cc:0});const o=M.get(m);
    if(s.casa){o.nc++;o.kc+=s.kwh;o.cc+=s.c}else{o.nf++;o.kf+=s.kwh;o.cf+=s.c;o.h+=emCasa(s)}});
  const mes=m=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'long',year:'numeric'}),k1=v=>v.toLocaleString('pt-PT',{maximumFractionDigits:1});
  const pp=(v,a,b)=>`<td class="${v>=0?'xmenos':'xmais'}">${v>=0?a+' '+eur(v):b+' '+eur(-v)}</td>`,ref=S.ref??0.35;
  let h=`<h4>Resumo por mês</h4><p class="xlgh"><label>Preço público de referência <input type="number" id="xref" min="0" max="2" step="0.01" inputmode="decimal" value="${ref}"> €/kWh</label> <small>o que pagarias num posto normal, sem procurar os baratos</small></p>`+
    `<div class="xtw"><table><thead><tr><th rowspan="2">Mês</th><th colspan="4">🔌 Fora de casa</th><th rowspan="2">Poupança fora de casa<br><small>vs ${eur(ref,2)}/kWh</small></th><th rowspan="2">Comparado com casa<br><small>mesma energia a ${eur(S.hp,3)}/kWh</small></th><th colspan="3">🏠 Em casa</th><th rowspan="2">Poupança em casa<br><small>vs ${eur(ref,2)}/kWh</small></th><th rowspan="2">Total pago</th><th rowspan="2">Poupança total<br><small>vs ${eur(ref,2)}/kWh</small></th></tr>`+
    `<tr><th>Sessões</th><th>kWh</th><th>Pago</th><th>Média €/kWh</th><th>Sessões</th><th>kWh</th><th>Pago</th></tr></thead><tbody>`;
  [...M].sort((a,b)=>a[0]<b[0]?1:-1).forEach(([m,o])=>{h+=`<tr><td>${mes(m)}</td><td>${o.nf||'—'}</td><td>${o.nf?k1(o.kf):'—'}</td><td>${o.nf?eur(o.cf):'—'}</td><td>${o.nf?eur(o.cf/o.kf,3):'—'}</td>`+
    (o.nf?pp(o.kf*ref-o.cf,'poupaste','pagaste mais')+pp(o.h-o.cf,'mais barato','mais caro'):'<td>—</td><td>—</td>')+
    `<td>${o.nc||'—'}</td><td>${o.nc?k1(o.kc):'—'}</td><td>${o.nc?eur(o.cc):'—'}</td>`+(o.nc?pp(o.kc*ref-o.cc,'poupaste','pagaste mais'):'<td>—</td>')+
    `<td><b>${eur(o.cf+o.cc)}</b></td>`+pp((o.kf+o.kc)*ref-o.cf-o.cc,'poupaste','pagaste mais').replace('<td ','<td style="font-weight:700" ')+`</tr>`});
  h+='</tbody></table></div><h4>Carregamentos</h4>';
  const G=new Map();L_.forEach((s,i)=>{const m=s.d.slice(0,7);if(!G.has(m))G.set(m,[]);G.get(m).push(i)});
  const ms=[...G.keys()].sort().reverse();
  ms.forEach((m,mi)=>{const ix=G.get(m).slice().reverse(),kk=ix.reduce((a,i)=>a+L_[i].kwh,0),cc=ix.reduce((a,i)=>a+L_[i].c,0);
    const ab=LGO.has(m)?LGO.get(m):mi===0;
    h+=`<details class="xlgm" data-m="${m}" ${ab?'open':''}><summary><b>${mes(m)}</b> · ${ix.length} ${ix.length===1?'carregamento':'carregamentos'} · ${k1(kk)} kWh · ${eur(cc)}</summary><ul class="xlgu">`+
      ix.map(i=>{const s=L_[i];if(i===LGE)return `<li class="xlge" data-i="${i}"><label>Data <input type="datetime-local" class="xe-d" value="${esc(s.d)}"></label>
<label>Posto <input type="text" class="xe-n" value="${esc(s.casa?'Casa':s.n)}"></label><label>Ficha <input type="text" class="xe-f" value="${esc(s.f||'')}"></label>
<label>kWh <input type="number" class="xe-k" min="0" step="0.01" inputmode="decimal" value="${s.kwh}"></label><label>Custo € <input type="number" class="xe-c" min="0" step="0.01" inputmode="decimal" value="${s.c}"></label>
<label class="ck"><input type="checkbox" class="xe-h" ${s.casa?'checked':''}> Em casa</label><span><button type="button" class="go" data-sv="${i}">Guardar</button> <button type="button" class="cl" data-cx="1">Cancelar</button></span></li>`;
        return `<li><span>${esc(s.d.slice(8,10)+'/'+s.d.slice(5,7)+' '+s.d.slice(11,16))} · <b>${esc(s.casa?'🏠 Casa':s.n)}</b>${s.l?' · '+esc(s.l):''}${s.f&&!s.casa?' · '+esc(s.f):''}</span><span>${s.kwh.toLocaleString('pt-PT')} kWh · ${eur(s.c)} · ${eur(s.c/s.kwh,3)}/kWh <button type="button" data-ed="${i}" title="Editar" aria-label="Editar este registo">✏️</button><button type="button" data-del="${i}" title="Apagar" aria-label="Apagar este registo">✕</button></span></li>`}).join('')+'</ul></details>'});
  el.innerHTML=h}
let LGE=-1;const LGO=new Map();
function logCsv(){const q=v=>{v=String(v??'');return /[;"\n]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v};
  return 'data;posto;localidade;operador;ficha;kwh;custo;casa\n'+S.log.map(s=>[s.d,s.casa?'Casa':s.n,s.l||'',s.o||'',s.f||'',String(s.kwh).replace('.',','),String(s.c).replace('.',','),s.casa?1:0].map(q).join(';')).join('\n')+'\n'}
function logImport(t){const ls=t.replace(/^\uFEFF/,'').split(/\r?\n/).slice(1).filter(Boolean).map(csvl);let n=0;
  const have=new Set(S.log.map(s=>s.d+'|'+s.n+'|'+s.kwh));
  ls.forEach(c=>{const kwh=nf(c[5]),cu=nf(c[6]);if(!c[0]||!kwh||cu==null)return;const casa=c[7]==='1';const s={d:c[0],n:casa?'Casa':c[1],l:c[2],o:c[3],f:c[4],kwh,c:cu,casa};
    const r=[...KM.values()].find(r=>r[0]===c[1]&&r[3]===c[2]);if(r)s.k=key(r);s.dc=/CCS|CHAdeMO|DC/.test(c[4]||'');if(have.has(s.d+'|'+s.n+'|'+s.kwh))return;S.log.push(s);n++});
  S.log.sort((a,b)=>a.d<b.d?-1:1);sv();logFill();return n}
// ---- modo carro: ecrã simples com os 3 postos baratos mais perto
const MC={on:false,w:null,lk:null,t:0,last:null};
function mcPick(){if(!ME)return {L:[],R:0};
  const base=cur.filter(([r])=>ep(r)!=null&&r[14]&&r[16]!=='O').map(([r,i])=>({r,i,d:dist(r)}));
  for(const R of [10,25,50,100]){const c=base.filter(x=>x.d<=R);if(c.length>=3||R===100){const t=x=>{const b=custo(x.r,x.i);return b?b.s.tot:1e9};c.sort((a,b)=>t(a)-t(b)||a.d-b.d);return {L:c.slice(0,3),R}}}}
function mcDraw(){if(!MC.on)return;const box=$('xmcl');
  if(!ME){box.innerHTML='<p class="xmcm">A obter a tua localização…</p>';return}
  const {L:Lx,R}=mcPick();$('xmcs').textContent=`Mais baratos para carregar ${S.sa}→${S.sb} % a menos de ${R} km · filtros do mapa ativos`;
  if(!Lx.length){box.innerHTML='<p class="xmcm">Nenhum posto com os filtros atuais por perto.</p>';return}
  box.innerHTML=Lx.map((x,k)=>{const b=custo(x.r,x.i);return `<div class="xmcc"><div class="xmcn"><span>${k+1}. ${esc(x.r[0])}</span><b>${eur(ep(x.r))}<small>/kWh</small></b></div>
<div class="xmci">${fk(x.d)} · ${esc(x.r[3])} · ${esc(x.r[4])}${x.r[9]?' · + '+eur(x.r[9])+' ativação':''}${b?` · ${S.sa}→${S.sb} %: ≈ ${eur(b.s.tot)}`:''}</div>
<div class="xmcv" data-p="${x.r[12]},${x.r[13]}">${x.r[16]?'Última leitura: '+(ESL[x.r[16]]||''):''}</div>
<a class="xmcg" href="https://www.google.com/maps/dir/?api=1&destination=${x.r[12]},${x.r[13]}" target="_blank" rel="noopener">Navegar ➜</a></div>`}).join('');
  if(location.protocol==='https:')fetch('/estado?p='+Lx.map(x=>x.r[12]+','+x.r[13]).join(';')).then(x=>x.ok?x.json():[]).then(j=>{
    box.querySelectorAll('.xmcv').forEach((el,k)=>{const v=j[k];if(v&&v.evses){const a=v.evses.AVAILABLE||0;el.innerHTML=`Agora: <b class="${a?'xok':'xko'}">${a} ${a===1?'livre':'livres'}</b>, ${(v.evses.CHARGING||0)} a carregar`}})}).catch(()=>{})}
function mcOpen(){MC.on=true;$('xmc').hidden=false;document.body.classList.add('xmcon');mcDraw();
  if(navigator.geolocation)MC.w=navigator.geolocation.watchPosition(p=>{const n={lat:p.coords.latitude,lon:p.coords.longitude,acc:p.coords.accuracy};
    const mv=!MC.last||hav(MC.last.lat,MC.last.lon,n.lat,n.lon)>0.5;ME=n;if(mv||Date.now()-MC.t>60000){MC.last=n;MC.t=Date.now();drawMe();mcDraw()}},
    ()=>{$('xmcl').innerHTML='<p class="xmcm">Sem acesso à localização. Ativa-a para este site.</p>'},{enableHighAccuracy:true,maximumAge:15000,timeout:20000});
  try{navigator.wakeLock&&navigator.wakeLock.request('screen').then(l=>MC.lk=l).catch(()=>{})}catch(e){}}
function mcClose(){MC.on=false;$('xmc').hidden=true;document.body.classList.remove('xmcon');if(MC.w!=null)navigator.geolocation.clearWatch(MC.w);MC.w=null;if(MC.lk){MC.lk.release().catch(()=>{});MC.lk=null}st.shown=60;render()}
document.addEventListener('visibilitychange',()=>{if(MC.on&&document.visibilityState==='visible'&&navigator.wakeLock)navigator.wakeLock.request('screen').then(l=>MC.lk=l).catch(()=>{})});
// ---- guardar no site (Cloudflare KV, função /dados) com um código pessoal: o mesmo em todos os aparelhos
const SYF=['fav','al','log','rts','hp','hk','loss','car','sa','sb','pm','tv','ref'];
const SY={c:'',t:null};
try{SY.c=localStorage.getItem('ev-sync')||''}catch(e){}
const syMsg=t=>{const e=$('xsys');if(e)e.textContent=t};
function syData(){const d={};SYF.forEach(k=>d[k]=S[k]);d.fav=[...FAV];return d}
function syPush(){if(!SY.c)return;clearTimeout(SY.t);SY.t=setTimeout(async()=>{try{
  const r=await fetch('dados',{method:'PUT',headers:{'X-Codigo':SY.c,'Content-Type':'application/json'},body:JSON.stringify({ts:S.ts||Date.now(),dados:syData()})});
  const j=await r.json().catch(()=>({}));syMsg(r.ok?'☁️ Guardado no site às '+new Date().toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'}):'☁️ Não guardou: '+(j.erro||'erro '+r.status))}catch(e){syMsg('☁️ Sem ligação ao site: fica guardado neste aparelho e envia na próxima alteração.')}},1500)}
function syApply(j){const d=j.dados||{};SYF.forEach(k=>{if(k in d)S[k]=d[k]});S.ts=j.ts;FAV=new Set(Array.isArray(S.fav)?S.fav:[]);
  for(const k in LD)if(!S.loss||!Array.isArray(S.loss[k])||S.loss[k].length!==5){S.loss=S.loss||{};S.loss[k]=LD[k].slice()}
  if(!Array.isArray(S.log))S.log=[];if(!Array.isArray(S.rts))S.rts=[];if(!S.al||typeof S.al!=='object')S.al={};
  try{localStorage.setItem(SK,JSON.stringify(Object.assign({},S,{ops:OPS?[...OPS]:null,fav:[...FAV]})))}catch(e){}
  CT='';favSync();rtFill();if(XV[S.car])$('xcar').value=S.car;$('xsa').value=S.sa;$('xsb').value=S.sb;$('xpm').value=S.pm;$('xtv').value=S.tv;cfgFill();alFill();logFill();render()}
async function syPull(){if(!SY.c)return;syMsg('☁️ A ler do site…');try{
  const r=await fetch('dados',{headers:{'X-Codigo':SY.c},cache:'no-store'}),j=await r.json().catch(()=>({}));
  if(!r.ok){syMsg('☁️ '+(j.erro||'erro '+r.status));return}
  if(j.ts&&j.ts>(S.ts||0)){syApply(j);syMsg('☁️ Dados do site carregados ('+new Date(j.ts).toLocaleString('pt-PT')+').')}
  else if((S.ts||0)>(j.ts||0)||!j.ts){S.ts=S.ts||Date.now();syPush();syMsg('☁️ A enviar os dados deste aparelho para o site…')}
  else syMsg('☁️ Ligado: tudo igual ao site.')}catch(e){syMsg('☁️ Sem ligação ao site (só funciona no site publicado).')}}
function sySync(){$('xsyc').value=SY.c;$('xsyl').hidden=!!SY.c;$('xsyd').hidden=!SY.c;if(!SY.c)syMsg('Desligado: os dados ficam só neste aparelho.')}
$('xsyg').addEventListener('click',()=>{const a=new Uint8Array(12);crypto.getRandomValues(a);$('xsyc').value=[...a].map(b=>'abcdefghjkmnpqrstuvwxyz23456789'[b%31]).join('').replace(/(.{4})(?=.)/g,'$1-')});
$('xsyl').addEventListener('click',()=>{const c=$('xsyc').value.trim();if(c.length<8){syMsg('O código tem de ter pelo menos 8 caracteres.');return}
  SY.c=c;try{localStorage.setItem('ev-sync',c)}catch(e){}sySync();syPull()});
$('xsyd').addEventListener('click',()=>{SY.c='';try{localStorage.removeItem('ev-sync')}catch(e){}sySync()});
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'&&SY.c)syPull()});
// ---- arrumação em menus: uma barra com botões; cada um abre um painel (um de cada vez)
function layout(){
  if($('xnav'))return;
  const f=$('f');if(!f)return;
  const q=s=>f.querySelector(s),par=el=>el&&el.closest('label')||el;
  const grp=(t,els)=>{const d=document.createElement('div');d.className='xg';d.innerHTML=`<div class="xgt">${t}</div><div class="xgb"></div>`;els.filter(Boolean).forEach(e=>d.lastChild.appendChild(e));return d};
  const area=document.createElement('div');area.id='xarea';area.className='xarea';f.before(area);
  const E={};['es','na','subpd','subio','ch','hd','xop','xcfp','xord','xfav','loc','mx','xinst','rt','xal','mud','xlgp','xsyp'].forEach(k=>E[k]=$(k));
  const chips=[...f.querySelectorAll('.chip[data-c]')];
  const mx=E.mx&&E.mx.closest('.rg'),pre=q('.pre');
  const pF=document.createElement('div');pF.className='xpanel';pF.id='xp-f';pF.hidden=true;
  pF.append(grp('Tipo de preço',chips),grp('Preço máximo',[mx,pre]),grp('Potência',[q('.xk')]),grp('Operadores',[E.xop]),
    grp('Estado e taxas',[par(E.es),par(E.na)]),grp('Assinaturas',[par(E.subpd),par(E.subio)]),grp('Mudanças de preço',[par(E.ch),E.hd]));
  const pC=document.createElement('div');pC.className='xpanel';pC.id='xp-c';pC.hidden=true;
  pC.append(grp('Carro e carga',[q('.xcf')]),grp('Casa e perdas',[E.xcfp]),
    Object.assign(document.createElement('p'),{className:'xgh',textContent:'O custo aparece em cada posto (com todas as fichas) e serve para "Ordenar: Custo do carregamento" e para o planeador de rotas.'}));
  E.xcfp.open=true;E.xcfp.querySelector('summary').hidden=true;E.xcfp.classList.add('xin');
  // barra rápida: localidade, ordenar, favoritos
  const quick=document.createElement('div');quick.className='xq';quick.append(E.loc,par(E.xord),E.xfav);
  // menus
  const M=[['f','🔎 Filtros',pF],['c','⚡ Custo',pC],['rt','🧭 Rota',E.rt],['xal','⭐ Alertas',E.xal],['mud','🔔 Mudanças',E.mud],['xlgp','📒 Carregamentos',E.xlgp],['xsyp','☁️ Sincronizar',E.xsyp]].filter(m=>m[2]);
  const nav=document.createElement('nav');nav.id='xnav';nav.className='xnav';nav.setAttribute('aria-label','Menus');
  nav.innerHTML=M.map(([k,t])=>`<button type="button" data-m="${k}" aria-expanded="false">${t}${k==='f'?' <span id="xfc" class="xbadge" hidden></span>':''}</button>`).join('');
  area.before(nav);nav.after(quick);
  f.hidden=true;area.appendChild(f); // fica escondido (guarda os seletores antigos)
  M.forEach(([k,,el])=>{area.appendChild(el);if(el.tagName==='DETAILS'){el.classList.add('xin');const s=el.querySelector(':scope>summary');if(s)s.hidden=true;el.hidden=!el.open}else el.hidden=true});
  const hdr=document.querySelector('header');if(hdr&&E.xinst)hdr.insertBefore(E.xinst,$('tm'));
  const show=k=>{M.forEach(([m,,el])=>{const on=m===k;if(el.tagName==='DETAILS'){if(el.open!==on)el.open=on;el.hidden=!on}else el.hidden=!on});
    nav.querySelectorAll('button').forEach(b=>b.setAttribute('aria-expanded',b.dataset.m===k));try{sessionStorage.setItem('ev-menu',k||'')}catch(e){}};
  nav.addEventListener('click',e=>{const b=e.target.closest('button[data-m]');if(!b)return;show(b.getAttribute('aria-expanded')==='true'?null:b.dataset.m)});
  // pedidos para abrir um painel (ex.: link #mudancas ou o 📍 da rota)
  const ini=M.find(([,,el])=>el.tagName==='DETAILS'&&el.open);let k0=ini?ini[0]:null;
  if(location.hash==='#mudancas')k0='mud';else if(!k0){try{k0=sessionStorage.getItem('ev-menu')||null}catch(e){}}
  M.forEach(([k,,el])=>{if(el.tagName==='DETAILS')el.addEventListener('toggle',()=>{if(el.open&&el.hidden)show(k)})});
  show(k0&&M.some(m=>m[0]===k0)?k0:null);
  document.addEventListener('click',fCount);document.addEventListener('change',fCount);fCount();
}
function fCount(){setTimeout(()=>{const b=$('xfc');if(!b)return;let n=0;
  const dc={p:true,a:true,g:true,c:true,s:false};for(const k in dc)if(!!st.cat[k]!==dc[k])n++;
  if(st.mx<MXA)n++;if(!allK())n++;if(OPS)n++;if(st.na)n++;if(st.es>0)n++;if(st.ch)n++;if(st.sub.pd||st.sub.io)n++;
  b.hidden=!n;b.textContent=n},0)}
return {opOk,kwOk,favOk,cmp,li,star,pop,init,pick,rsum,vivo,fit:()=>{const f=fitNx;fitNx=false;return f}};
})();
/*/xt*/
"""
X_HOOKS = [
    ("&&(!st.op||r[4]===st.op)", "&&X.opOk(r)"),
    ("&&(st.kw<0?((+r[5]||0)>0&&(+r[5]||0)<=-st.kw):(+r[5]||0)>=st.kw)", "&&X.kwOk(r)&&X.favOk(r)"),
    (".sort((x,y)=>RT.off?RT.at[x[1]]-RT.at[y[1]]:(ep(x[0])??9)", ".sort((x,y)=>RT.off?RT.at[x[1]]-RT.at[y[1]]:X.cmp(x,y)||(ep(x[0])??9)"),
    ('<span class="nm">${esc(r[0])}', '<span class="nm">${X.star(r)}${esc(r[0])}'),
    ("<span class=\"pr\">${ep(r)==null?'—':eur(ep(r))}</span>", "<span class=\"pr\">${ep(r)==null?'—':eur(ep(r))}${X.li(r,i)}</span>"),
    ('<div class="lv" data-p=', '${X.pop(r)}<div class="lv" data-p='),
    ("(st.loc||st.op)", "(st.loc||st.op||X.fit())"),
    ("  sync();render();\n  const dk=", "  X.init();/*xh*/sync();render();\n  const dk="),
    ("function pickStops(total,first,au){", "function pickStops(total,first,au){const xp=X.pick(total,first,au);if(xp)return xp;"),
    ("    if(fail)h+='<div class=\"err\">", "    h+=X.rsum(stops);\n    if(fail)h+='<div class=\"err\">"),
    (":'Estado ao vivo indisponível agora.'}", ":'Estado ao vivo indisponível agora.';X.vivo(el,j)}"),
]


def aplicar_extras_ui(html):
    """Filtros de potencia (AC/DC) e operadores, custo estimado por ficha com curva de carga, historico de preco,
    favoritos, rotas guardadas e localizacao. Blocos marcados: retira e volta a pôr. Se a pagina nao tiver
    os trechos esperados, deixa-a como esta (nao estraga a atualizacao)."""
    import re
    s = html
    s = re.sub(r"<!--xf-->.*?<!--/xf-->\n?", "", s, flags=re.S)
    s = re.sub(r"<!--xr-->.*?<!--/xr-->", "", s, flags=re.S)
    s = re.sub(r"<!--xn-->.*?<!--/xn-->", "", s, flags=re.S)
    s = re.sub(r"<!--xal-->.*?<!--/xal-->\n?", "", s, flags=re.S)
    s = re.sub(r"<!--xpwa-->.*?<!--/xpwa-->", "", s, flags=re.S)
    s = re.sub(r"<!--xlg-->.*?<!--/xlg-->\n?", "", s, flags=re.S)
    s = re.sub(r"<!--xmcb-->.*?<!--/xmcb-->", "", s, flags=re.S)
    s = re.sub(r'<style id="xcss">.*?</style>', "", s, flags=re.S)
    s = re.sub(r"/\*xt\*/.*?/\*/xt\*/\n?", "", s, flags=re.S)
    try:
        for a, b in X_HOOKS:  # cada gancho entra uma so vez
            if b in s:
                continue
            if s.count(a) != 1:
                raise ValueError(a)
            s = s.replace(a, b)
        for a, b in (('<label class="ck"><input type="checkbox" id="na">', X_HTML_F + '<label class="ck"><input type="checkbox" id="na">'),
                     ('<button type="button" id="rcl" class="cl">Limpar</button>', '<button type="button" id="rcl" class="cl">Limpar</button>' + X_HTML_R),
                     ("</head>", X_CSS + X_PWA + "</head>"),
                     ('<div class="wrap">', X_ALERTAS + X_LOG + '<div class="wrap">'),
                     ('<button class="chip" id="tm"', X_MCB + '<button class="chip" id="tm"'),
                     ("// ---------- Rotas ----------", X_JS + "// ---------- Rotas ----------")):
            if s.count(a) != 1:
                raise ValueError(a)
            s = s.replace(a, b)
    except ValueError as e:
        print(f"  aviso: extras do site nao aplicados (falta o trecho {str(e)[:60]!r}); o resto foi atualizado.")
        return html
    if s.count("Os preços na Electroverse mudam:") == 1:
        s = s.replace("Os preços na Electroverse mudam:", X_NOTA + "Os preços na Electroverse mudam:")
    return s


def _ntfy(titulo, linhas, prioridade=3, tags=("electric_plug",), clique=None):
    """Envia uma mensagem para a app ntfy (variavel NTFY_TOPIC). Devolve False se nao houver topico."""
    topico = os.environ.get("NTFY_TOPIC", "").strip()
    if not topico:
        print("Aviso: NTFY_TOPIC nao definido, nada enviado.")
        return False
    corpo = {"topic": topico, "title": titulo, "message": "\n".join(linhas) or "Ver no site.",
             "tags": list(tags), "priority": prioridade, "click": clique or SITE_URL}
    email = os.environ.get("NTFY_EMAIL", "").strip()
    if email:
        corpo["email"] = email
    servidor = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(servidor + "/", data=json.dumps(corpo).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(f"Aviso enviado ({resp.status}): {titulo}")
    return True


def _alertas_site():
    """Favoritos e limites guardados no site (funcao /dados), com o codigo pessoal no segredo SYNC_CODE."""
    cod = os.environ.get("SYNC_CODE", "").strip()
    if not cod:
        return {}
    try:
        req = urllib.request.Request(SITE_URL + "dados", headers={"X-Codigo": cod, "User-Agent": "electro-atualizacao/1"})
        j = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8") or "{}")
    except Exception as e:
        print(f"  aviso: nao consegui ler os favoritos do site ({e})")
        return {}
    d = (j or {}).get("dados") or {}
    al, out = d.get("al") or {}, {}
    for k in d.get("fav") or []:
        p = str(k).split("|")
        if len(p) < 3:
            continue
        a = al.get(k) or {}
        lim = a.get("l")
        out[(p[0], p[1], "|".join(p[2:]))] = {"limite": float(lim) if isinstance(lim, (int, float)) else None,
                                              "avariado": a.get("o") is not False}
    print(f"  favoritos lidos do site: {len(out)}")
    return out


def ler_alertas():
    """alertas.csv (na pasta do script, copiado do site): nome;morada;codigo_postal;limite;avariado.
    Junta os favoritos guardados no site (segredo SYNC_CODE), que tem prioridade."""
    fich = os.path.join(AQUI, "alertas.csv")
    if not os.path.exists(fich):
        return _alertas_site()
    out = {}
    with open(fich, encoding="utf-8-sig", newline="") as f:
        for r in csv.reader(f, delimiter=";"):
            if len(r) < 3 or r[0] == "nome":
                continue
            lim = None
            try:
                lim = float(r[3].replace(",", ".")) if len(r) > 3 and r[3].strip() else None
            except ValueError:
                pass
            out[(r[0], r[1], r[2])] = {"limite": lim, "avariado": not (len(r) > 4 and r[4].strip() == "0")}
    out.update(_alertas_site())
    return out


def _pts(fich):
    html = open(fich, encoding="utf-8").read()
    i = html.find("const PTS="); j = html.find("];</script>", i) + 1
    return json.loads(html[i + len("const PTS="):j].replace("<\\/", "</"))


def avisar_favoritos(L_hoje, site=None):
    """Avisos dos favoritos com mudanca de preco hoje: abaixo do limite, acima do limite, subida grande."""
    al = ler_alertas()
    if not al:
        return
    if site:  # comparar diretamente com a versao do site antes da recolha de hoje (apanha todos os precos)
        bak = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(site))), f"site_antes_{time.strftime('%Y-%m-%d')}.html")
        if os.path.exists(bak) and os.path.exists(site):
            try:
                velho = {(x[0], x[1], x[2]): x[7] for x in _pts(bak)}
                fmt = lambda v: "" if v is None else f"{v:.2f}".replace(".", ",")
                L_hoje = [["", "preco", x[0], x[1], x[2], x[4], x[3], fmt(velho.get((x[0], x[1], x[2]))), fmt(x[7]), ""]
                          for x in _pts(site) if (x[0], x[1], x[2]) in al and (x[0], x[1], x[2]) in velho]
            except Exception as e:
                print(f"  aviso: nao consegui comparar com {bak} ({e}); uso o historico.")
    f = lambda v: float(v.replace(",", ".")) if v else None
    e = lambda v: "sem preço" if v is None else f"{v:.2f}".replace(".", ",") + " €"
    linhas, urg = [], False
    for r in L_hoje:
        a = al.get((r[2], r[3], r[4]))
        if not a:
            continue
        antes, dep = f(r[7]), f(r[8])
        lim, nome = a["limite"], f"{r[2][:32]} ({r[6]})"
        if lim is not None and dep is not None and dep < lim and (antes is None or antes >= lim):
            linhas.append(f"✅ {nome}: {e(antes)} → {e(dep)}, abaixo do teu limite de {e(lim)}"); urg = True
        elif lim is not None and antes is not None and antes < lim and (dep is None or dep >= lim):
            linhas.append(f"⬆️ {nome}: {e(antes)} → {e(dep)}, deixou de estar abaixo de {e(lim)}")
        elif antes and dep is not None and dep >= antes * 1.25 and dep - antes >= 0.05:
            linhas.append(f"⚠️ {nome}: subiu {round((dep / antes - 1) * 100)} % ({e(antes)} → {e(dep)})")
        elif antes is not None and dep is not None and abs(dep - antes) >= 0.005:
            linhas.append(f"{'⬇️' if dep < antes else '⬆️'} {nome}: {e(antes)} → {e(dep)}")
    if linhas:
        _ntfy(f"⭐ Favoritos: {len(linhas)} {'mudança' if len(linhas) == 1 else 'mudanças'} de preço", linhas,
              prioridade=5 if urg else 4, tags=("star",))


def avisar_estado(P, antes):
    """Favoritos (alertas.csv) que ficaram fora de servico ou voltaram a funcionar desde a leitura anterior."""
    al = ler_alertas()
    if not al or not os.environ.get("NTFY_TOPIC", "").strip():
        return
    linhas = []
    for x, est0 in zip(P, antes):
        a = al.get((x[0], x[1], x[2]))
        if not a or not a["avariado"]:
            continue
        est = x[16] if len(x) > 16 else None
        if est == "O" and est0 != "O":
            linhas.append(f"⚠️ {x[0][:32]} ({x[3]}): fora de serviço")
        elif est0 == "O" and est in ("A", "C"):
            linhas.append(f"✅ {x[0][:32]} ({x[3]}): voltou a funcionar")
    if linhas:
        try:
            _ntfy("⭐ Favoritos: estado dos postos", linhas, prioridade=4, tags=("warning",))
        except Exception as e:
            print(f"Aviso de estado nao enviado: {e}")


PWA_MANIFEST = {
    "name": "Carregadores Electroverse", "short_name": "Carregadores", "lang": "pt-PT",
    "start_url": "./", "scope": "./", "display": "standalone", "background_color": "#ffffff", "theme_color": "#1f6feb",
    "description": "Preços, estado e rotas dos carregadores da Electroverse",
    "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
              {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
}
PWA_SW = """// Guarda a pagina para abrir sem rede (os favoritos e os precos da ultima versao). Gerado por atualizar_pt_es.py
const C='ev-v2';
self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.addAll(['./','manifest.webmanifest','icon-192.png','icon-512.png','ocupacao.json','historico.csv']).catch(()=>{})))});
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname.startsWith('/estado')||u.pathname.startsWith('/dados'))return;
  e.respondWith(fetch(e.request).then(r=>{if(r.ok){const k=r.clone();caches.open(C).then(c=>c.put(e.request,k))}return r})
    .catch(()=>caches.match(e.request).then(r=>r||(e.request.mode==='navigate'?caches.match('./'):undefined)).then(r=>r||Response.error())))});
"""


def _png(n):
    """Icone: quadrado azul com um raio branco (sem bibliotecas externas)."""
    import zlib
    raio = [(0.56, 0.12), (0.26, 0.56), (0.47, 0.56), (0.40, 0.88), (0.74, 0.42), (0.53, 0.42), (0.62, 0.12)]
    def dentro(x, y):
        c, j = False, len(raio) - 1
        for i in range(len(raio)):
            xi, yi = raio[i]; xj, yj = raio[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                c = not c
            j = i
        return c
    linhas = bytearray()
    for py in range(n):
        linhas.append(0)
        for px in range(n):
            x, y = (px + 0.5) / n, (py + 0.5) / n
            linhas += b"\xff\xff\xff" if dentro(x, y) else b"\x1f\x6f\xeb"
    ch = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0)) +
            ch(b"IDAT", zlib.compress(bytes(linhas), 9)) + ch(b"IEND", b""))


def atualizar_ocupacao(P, site):
    """ocupacao.json ao lado do index.html: por posto (lat,lon com 5 casas), 16 janelas de 3 horas
    (0-7 dias uteis, 8-15 fim de semana, hora de Lisboa); em cada uma 2 digitos base 36: leituras e vezes ocupado."""
    from datetime import datetime, timezone
    try:
        from zoneinfo import ZoneInfo
        agora = datetime.now(ZoneInfo("Europe/Lisbon"))
    except Exception:
        agora = datetime.now(timezone.utc)
    slot = (8 if agora.weekday() >= 5 else 0) + agora.hour // 3
    fich = os.path.join(os.path.dirname(os.path.abspath(site)), "ocupacao.json")
    try:
        S = json.load(open(fich, encoding="utf-8")).get("s", {})
    except Exception:
        S = {}
    B = "0123456789abcdefghijklmnopqrstuvwxyz"
    n = 0
    for x in P:
        est = x[16] if len(x) > 16 else None
        if est not in ("A", "C"):
            continue
        k = f"{x[12]:.5f},{x[13]:.5f}"
        v = S.get(k, "0" * 32)
        if len(v) != 32:
            v = "0" * 32
        a, b = int(v[2 * slot], 36) + 1, int(v[2 * slot + 1], 36) + (est == "C")
        if a > 35:  # mantem a proporcao e da mais peso as leituras recentes
            a, b = (a + 1) // 2, (b + 1) // 2
        S[k] = v[:2 * slot] + B[a] + B[min(b, a)] + v[2 * slot + 2:]
        n += 1
    with open(fich, "w", encoding="utf-8") as f:
        json.dump({"v": 1, "atualizado": agora.strftime("%Y-%m-%d %H:%M"), "s": S}, f, separators=(",", ":"))
    print(f"  ocupacao: {n} postos com leitura na janela {slot} ({fich})")


def escrever_pwa(site):
    """Ficheiros para instalar o site como app (manifest, service worker, icones), ao lado do index.html."""
    pasta = os.path.dirname(os.path.abspath(site))
    try:
        with open(os.path.join(pasta, "manifest.webmanifest"), "w", encoding="utf-8") as f:
            json.dump(PWA_MANIFEST, f, ensure_ascii=False, indent=1)
        with open(os.path.join(pasta, "sw.js"), "w", encoding="utf-8") as f:
            f.write(PWA_SW)
        for n in (192, 512):
            p = os.path.join(pasta, f"icon-{n}.png")
            if not os.path.exists(p):
                with open(p, "wb") as f:
                    f.write(_png(n))
    except OSError as e:
        print(f"  aviso: ficheiros da app nao escritos ({e})")


def avisar(site):
    """Envia para o telemovel (ntfy) um resumo das mudancas de preco de hoje. Precisa da variavel NTFY_TOPIC."""
    import csv
    topico = os.environ.get("NTFY_TOPIC", "").strip()
    if not topico:
        print("Aviso: NTFY_TOPIC nao definido, nada enviado.")
        return
    fich = os.path.join(os.path.dirname(os.path.abspath(site)), "historico.csv")
    if not os.path.exists(fich):
        print(f"Aviso: nao encontrei {fich}, nada enviado.")
        return
    with open(fich, encoding="utf-8-sig", newline="") as f:
        L = [r for r in csv.reader(f, delimiter=";") if r and r[0] != "data"]
    dia = time.strftime("%Y-%m-%d")
    L = [r for r in L if r[0] == dia]
    try:
        avisar_favoritos(L, site)
    except Exception as e:
        print(f"Aviso dos favoritos nao enviado: {e}")
    if not L:
        print(f"Aviso: sem mudancas em {dia}, nada enviado.")
        return
    f = lambda v: float(v.replace(",", ".")) if v else None
    e = lambda v: "sem preço" if v is None else f"{v:.2f}".replace(".", ",") + " €"
    bar, car, nov, sai = [], [], [], []
    for r in L:
        a, d = f(r[7]), f(r[8])
        if r[1] == "novo" or (r[1] == "preco" and a is None and d is not None):
            nov.append((d if d is not None else 9, r, a, d))
        elif r[1] == "saiu" or d is None:
            sai.append(r)
        elif d < a - 1e-4:
            bar.append((d, r, a, d))
        elif d > a + 1e-4:
            car.append((a - d, r, a, d))
    bar.sort(key=lambda t: t[0]); car.sort(key=lambda t: t[0]); nov.sort(key=lambda t: t[0])
    linhas = []
    nome = lambda r: f"{r[2][:32]} ({r[6]})"
    for _, r, a, d in bar[:6]:
        linhas.append(f"⬇️ {nome(r)}: {e(a)} → {e(d)}")
    for _, r, a, d in [t for t in nov if t[3] is not None and t[3] < 0.20][:3]:
        linhas.append(f"🆕 {nome(r)}: {e(d)}")
    for _, r, a, d in car[:3]:
        linhas.append(f"⬆️ {nome(r)}: {e(a)} → {e(d)}")
    resto = len(L) - len(linhas)
    if resto > 0:
        linhas.append(f"+ {resto} outras mudanças no site.")
    dd = dia[8:10] + "/" + dia[5:7]
    titulo = f"Electroverse {dd}: {len(bar)} mais baratos, {len(car)} mais caros, {len(nov)} novos"
    abaixo20 = any(t[3] is not None and t[3] < 0.20 for t in bar + nov)
    corpo = {"topic": topico, "title": titulo, "message": "\n".join(linhas) or "Ver no site.",
             "tags": ["electric_plug"], "priority": 4 if abaixo20 else 3,
             "click": SITE_URL + "#mudancas"}
    email = os.environ.get("NTFY_EMAIL", "").strip()
    if email:
        corpo["email"] = email
    servidor = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(servidor + "/", data=json.dumps(corpo).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(f"Aviso enviado ({resp.status}): {titulo}")


def main():
    ap = argparse.ArgumentParser(description="Recolhe precos da Electroverse (Portugal e Espanha) e atualiza o site.")
    ap.add_argument("--paises", default="PRT", help="PRT (por omissao so Portugal)")
    ap.add_argument("--max", type=float, default=0.20, help="limite em EUR/kWh (por omissao 0.20)")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--out", default=AQUI, help="pasta dos CSV e do progresso (por omissao a do script)")
    ap.add_argument("--site", default=os.path.join(AQUI, "site", "index.html"), help="pagina a atualizar")
    ap.add_argument("--csv", help="nao recolhe: usa este CSV 'todos' ja feito para atualizar o site")
    ap.add_argument("--sem-site", action="store_true", help="so recolhe e grava os CSV")
    ap.add_argument("--so-estado", action="store_true",
                    help="nao recolhe precos: so atualiza o estado (livre/fora de servico) dos postos do site (minutos)")
    ap.add_argument("--publicar", action="store_true", help="no fim publica no Cloudflare Pages (wrangler)")
    ap.add_argument("--avisar", action="store_true",
                    help="so envia para o telemovel (ntfy, variavel NTFY_TOPIC) o resumo das mudancas de hoje do historico.csv")
    a = ap.parse_args()
    if a.avisar:
        avisar(a.site)
        return
    paises = [p.strip().upper() for p in a.paises.split(",") if p.strip()]
    for p in paises:
        if p not in PAISES:
            raise SystemExit(f"Pais desconhecido: {p} (use PRT e/ou ESP)")
    tag = {"PRT": "pt", "ESP": "es"}
    tag = "_".join(tag[p] for p in paises)
    stamp = time.strftime("%Y-%m-%d")
    os.makedirs(a.out, exist_ok=True)

    if a.so_estado:
        import re
        html = open(a.site, encoding="utf-8").read()
        i = html.find("const PTS="); j = html.find("];</script>", i) + 1
        P = json.loads(html[i + len("const PTS="):j].replace("<\\/", "</"))
        m = re.search(r'<meta name="ev-paises" content="([^"]*)">', html)
        pa = m.group(1).split(",") if m else ["PRT"]
        print(f"A ler o estado atual dos postos ({', '.join(pa)})...", flush=True)
        antes = [x[16] if len(x) > 16 else None for x in P]
        n, tot = estados_no_pts(P, pa)
        from collections import Counter
        c = Counter(x[16] for x in P)
        print(f"  {n} de {len(P)} postos com estado: {c.get('A',0)} livres, {c.get('C',0)} a carregar, "
              f"{c.get('O',0)} fora de servico, {c.get('U',0)} sem estado.")
        pts = json.dumps(P, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        html = html[:i] + "const PTS=" + pts + html[j:]
        html = garantir_estado_ui(html, time.strftime("%d/%m %H:%M"))
        open(a.site, "w", encoding="utf-8").write(html)
        escrever_pwa(a.site)
        print(f"Site atualizado: {a.site}")
        try:
            atualizar_ocupacao(P, a.site)
        except Exception as e:
            print(f"  aviso: ocupacao nao atualizada ({e})")
        avisar_estado(P, antes)
        rows = None
    elif a.csv:
        rows = ler_csv(a.csv)
        print(f"{len(rows)} postos lidos de {a.csv}")
    else:
        rows = recolher(paises, a.max, a.workers, a.out, stamp)
        if not rows:
            raise SystemExit("Nenhum posto recolhido.")
        allf, cheapf = gravar_csv(rows, a.max, a.out, stamp, tag)
        for p in paises:
            pr = [r for r in rows if r["pais"] == p]
            print(f"{PAISES[p]['nome']}: {len(pr)} postos, {sum(r['abaixo_limite'] for r in pr)} abaixo de {a.max:.2f} EUR/kWh.")
        print(f"  {cheapf}\n  {allf}")
    if a.sem_site:
        return
    if not a.so_estado:
        refazer_site(a, rows, paises, stamp)
    if a.publicar:
        publicar()


HIST_CAB = ["data", "tipo", "nome", "morada", "codigo_postal", "operador", "cidade", "preco_min_antes", "preco_min_depois", "preco_max_depois"]


def gravar_historico(P, pastas, dia):
    """Acrescenta ao historico.csv (em cada pasta indicada) as alteracoes de preco de hoje. Idempotente por dia."""
    import csv
    novas = []
    for x in P:
        ant = x[15]
        if ant is None:
            continue
        tipo = "novo" if ant == "novo" else "preco"
        antes = "" if ant in ("novo", -1) else f"{float(ant):.2f}".replace(".", ",")
        novas.append([dia, tipo, x[0], x[1], x[2], x[4], x[3], antes,
                      f"{x[7]:.2f}".replace(".", ",") if x[7] is not None else "",
                      f"{x[8]:.2f}".replace(".", ",") if x[8] is not None else ""])
    for pasta in pastas:
        if not pasta or not os.path.isdir(pasta):
            continue
        fich = os.path.join(pasta, "historico.csv")
        antigas = []
        if os.path.exists(fich):
            with open(fich, encoding="utf-8-sig", newline="") as f:
                antigas = [r for r in csv.reader(f, delimiter=";") if r and r[0] != "data"]
        chaves_novas = {(r[0], r[2], r[3], r[4]) for r in novas}
        antigas = [r for r in antigas if (r[0], r[2], r[3], r[4]) not in chaves_novas]  # so troca as linhas repetidas do mesmo dia
        with open(fich, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(HIST_CAB)
            w.writerows(antigas + novas)
        print(f"  historico: {fich} ({len(novas)} alteracoes em {dia})")


def refazer_site(a, rows, paises, stamp):
    import re, shutil
    if not os.path.exists(a.site):
        raise SystemExit(f"Nao encontrei a pagina {a.site}")
    html = open(a.site, encoding="utf-8").read()
    i = html.find("const PTS="); j = html.find("];</script>", i) + 1
    antigos = json.loads(html[i + len("const PTS="):j].replace("<\\/", "</"))
    m = re.search(r'<meta name="ev-paises" content="([^"]*)">', html)
    paises_antes = m.group(1).split(",") if m else ["PRT"]
    m = re.search(r"preços recolhidos a (\d\d/\d\d)/\d{4}", html)
    prev = m.group(1) if m else "?"
    hoje = time.strftime("%d/%m/%Y")
    P = para_pts(rows, a.max)
    nmud, morad = marcar_mudancas(P, antigos, paises_antes)
    novo = atualizar_pagina(html, P, paises, prev, hoje, nmud)
    bak = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(a.site))), f"site_antes_{stamp}.html")
    if not os.path.exists(bak):  # copia fora da pasta site (para nao ser publicada)
        shutil.copyfile(a.site, bak)
    open(a.site, "w", encoding="utf-8").write(novo)
    escrever_pwa(a.site)
    dia_iso = time.strftime("%Y-%m-%d")
    gravar_historico(P, [os.path.dirname(os.path.abspath(a.site)), os.path.join(AQUI, "cf", "site")], dia_iso)
    print(f"Site atualizado: {a.site} ({len(P)} postos; {nmud} mudaram desde {prev}; {morad} moradas cortadas repostas).")
    print(f"  copia da versao anterior: {bak}")
    ruas = os.path.join(AQUI, "mapa_ruas.html")
    if os.path.exists(ruas):
        shutil.copyfile(a.site, ruas); print(f"  e copiado para {ruas}")



def publicar():
    """Publica o site no Cloudflare Pages (o Netlify ja nao e usado: plano gratuito bloqueado)."""
    import subprocess
    pasta = os.path.join(AQUI, "cf")
    cmd = ["npx", "--yes", "wrangler@3", "pages", "deploy", "site",
           "--project-name", "electro-estado-carregadores", "--branch", "main", "--commit-dirty=true"]
    print("A publicar no Cloudflare:", " ".join(cmd), flush=True)
    r = subprocess.run(cmd, cwd=pasta, shell=(os.name == "nt"))
    if r.returncode:
        raise SystemExit("O wrangler deploy falhou (ver mensagens acima).")


if __name__ == "__main__":
    main()
