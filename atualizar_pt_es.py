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
                row["lido"] = int(time.time() // 60)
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


def _fich_rapido(pasta):
    return os.path.join(os.environ.get("RUNNER_TEMP") or pasta, "rapido_mudancas.json")


def mudanca_preco(ant, row):
    """O que mudou no preco de um posto entre duas leituras: {t: baixou|subiu|mudou, txt}. None se so mudaram tomadas."""
    e = lambda v: "sem preço" if v is None else f"{v:.2f}".replace(".", ",") + " €"
    def tom(r):
        d = {}
        for c in json.loads(r.get("conectores") or "[]") or []:
            d.setdefault((c[0], c[1]), (c[2], c[3] or 0, c[4] or 0))
        return d
    A, B = tom(ant), tom(row)
    dif = [(k, A[k], B[k]) for k in B if k in A and A[k] != B[k]]
    if not dif:
        return None
    k, a, b = min(dif, key=lambda x: (9 if x[2][0] is None else x[2][0]))
    tomada = "" if len(dif) == len(B) else f" · {k[0]}" + (f" {k[1]:g} kW" if k[1] else "")
    if a[0] != b[0]:
        q, x, y = "", a[0], b[0]
    elif a[1] != b[1]:
        q, x, y = "ativação ", a[1], b[1]
    else:
        q, x, y = "por minuto ", a[2], b[2]
    f3 = (lambda v: f"{v:.3f}".replace(".", ",") + " €") if q == "por minuto " else e
    t = "mudou" if x is None or y is None else "baixou" if y < x else "subiu"
    return {"t": t, "p": 9 if b[0] is None else b[0], "txt": f"{(row['nome'] or '')[:32]} ({row['cidade'] or ''}){tomada}: {q}{f3(x)} → {f3(y)}"}


def recolher_rapido(paises, workers, lim, pasta, site):
    """Rele so os favoritos, os postos com alguma tomada abaixo do limite e os que faltam na ultima recolha; os
    outros ficam com o ultimo preco lido. Acrescenta ao ficheiro da ultima recolha, sem criar o de hoje: assim a
    recolha completa do dia nao se da por feita."""
    global BOXES
    import glob
    BOXES = [b for p in paises for b in PAISES[p]["boxes"]]
    fichs = sorted(glob.glob(os.path.join(pasta, f"recolha_{'_'.join(paises).lower()}_[0-9]*.jsonl")))
    feitos = {}
    for fich in fichs:  # do mais antigo para o mais recente
        with open(fich, encoding="utf-8") as f:
            for ln in f:
                try:
                    d = json.loads(ln); feitos[d["pk"]] = d["row"]
                except Exception:
                    pass
    if not feitos:
        raise SystemExit("Sem uma recolha completa guardada: corre primeiro o modo precos.")
    ids = sorted(collect_ids())
    fav = set(ler_alertas())
    e_fav = lambda r: (r["nome"] or "", r["morada"] or "", r["codigo_postal"] or "") in fav
    favs = {pk for pk in ids if feitos.get(pk) and e_fav(feitos[pk])}
    baratos = {pk for pk in ids if feitos.get(pk) and feitos[pk]["abaixo_limite"]}
    novos = {pk for pk in ids if pk not in feitos}
    if len(novos) > 0.2 * len(ids):
        raise SystemExit(f"A ultima recolha esta incompleta (faltam {len(novos)} postos): corre o modo precos.")
    alvo = sorted(favs | baratos | novos)
    print(f"Atualizacao rapida: {len(alvo)} postos a reler ({len(favs)} favoritos, {len(baratos)} abaixo de {lim:.2f} EUR/kWh, {len(novos)} por ler).", flush=True)
    t0, lidos, mud, lista = time.time(), 0, 0, []
    with open(fichs[-1], "a", encoding="utf-8") as out, ThreadPoolExecutor(workers) as ex:
        for pk, L in zip(alvo, ex.map(fetch_location, alvo)):
            if L is None:
                continue  # sem resposta: fica o preco anterior
            row, ant = (linha_posto(pk, L, lim) if L.get("country") in paises else None), feitos.get(pk)
            if row:
                row["lido"] = int(time.time() // 60); lidos += 1
                if ant and ant.get("conectores") != row["conectores"]:
                    mud += 1
                    m = mudanca_preco(ant, row)
                    if m:
                        lista.append(m)
                    print(f"  mudou: {row['nome']} ({row['cidade']}): {ant['preco_kwh_min']} -> {row['preco_kwh_min']}", flush=True)
            feitos[pk] = row
            out.write(json.dumps({"pk": pk, "row": row}, ensure_ascii=False) + "\n"); out.flush()
    with open(_fich_rapido(pasta), "w", encoding="utf-8") as f:  # para o aviso no telemovel, no fim (--avisar-rapido)
        json.dump({"lidos": lidos, "mudancas": lista}, f, ensure_ascii=False)
    print(f"  {lidos} postos relidos em {(time.time() - t0) / 60:.0f} min; {mud} com precos ou tomadas diferentes.")
    rows = [feitos[pk] for pk in ids if feitos.get(pk)]
    for pk in ids:
        if feitos.get(pk):
            feitos[pk]["estado"] = ESTADOS[pk][0]
    antes = len(_pts(site))
    if len(rows) < 0.95 * antes:
        raise SystemExit(f"So {len(rows)} postos, quando o site tem {antes}: nao mexo no site.")
    return rows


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
                  cj, COD.get(r.get("estado") or "", None), r.get("lido"), r.get("pais") or "PRT"])
    return P


def marcar_mudancas(P, antigos, paises_antes):
    """Indice 15: None = igual; preco antigo; -1 = antes sem preco; 'novo' = posto novo barato.
    Indice 16: estado; indice 17: conectores [ficha, kW, EUR/kWh, ativacao, EUR/min, quantos];
    indice 18: quando o preco foi lido (minutos desde 1970, UTC; None se nao se sabe)."""
    key = lambda la, lo: (round(la, 5), round(lo, 5))
    porc = {}
    for o in antigos:
        porc.setdefault(key(o[12], o[13]), []).append(o)
    usados, n, morad = set(), 0, 0
    for x in P:
        pais = x.pop()  # tira o pais (o mapa nao o usa)
        lido = x.pop()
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
        x.append(lido)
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
    return garantir_estado_ui(html, agora_pt())


def aplicar_assinaturas(html):
    """Acrescenta as assinaturas PowerDot (-25%) e IONITY (-40%) no preco do kWh, com caixas de seleção. Idempotente."""
    if 'id="subpd"' in html:
        # desconto da IONITY em Portugal: 38 % (electroverse.com, dez/2026)
        html = html.replace("Assinatura IONITY (−40% kWh)", "Assinatura IONITY (−38% kWh)").replace("io:{op:'IONITY',d:0.40}", "io:{op:'IONITY',d:0.38}").replace("desce 25% ou 40%", "desce 25% ou 38%")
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

def agora_pt():
    """Dia e hora de Portugal, para mostrar no site (o GitHub corre em UTC)."""
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Lisbon")).strftime("%d/%m %H:%M")
    except Exception:
        return time.strftime("%d/%m %H:%M")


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
    html = aplicar_portagens(html)
    html = aplicar_altitude(html)
    html = aplicar_mudancas_ui(html)
    html = aplicar_extras_ui(html)
    html = aplicar_tomadas(html)
    html = aplicar_rota_lista(html)
    html = aplicar_rota_cartao(html)
    html = aplicar_graficos(html)
    html = aplicar_navegar(html)
    html = aplicar_elink(html)
    html = aplicar_obd_ui(html)
    html = aplicar_ponto_vivo(html)
    return html


def aplicar_ponto_vivo(html):
    """Estado ao vivo: pergunta pelas coordenadas da Electroverse. O indice 19 so existe nos postos que vem da MOBI.E
    (postos_mobie.py): "lat,lon,m" se a Electroverse nao tem o posto (functions/estado.js da entao o estado da MOBI.E, com a
    hora da leitura em asof) ou as coordenadas que a Electroverse lhe da, se foram corrigidas."""
    import re
    html = re.sub(r"<script>const evq=.*?</script>", "", html)
    html = _rep(html, "<script>const PTS=", "<script>const evq=r=>r[19]||r[12]+','+r[13],evm=r=>/,m$/.test(r[19]||''),"
                "evh=j=>j&&j.asof?new Date(j.asof).toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'}):'';</script><script>const PTS=")
    html = html.replace("x=>x.r[12]+','+x.r[13]).join(';')", "x=>evq(x.r)).join(';')").replace("'/estado?p='+r[12]+','+r[13]", "'/estado?p='+evq(r)")
    html = re.sub(r'<div class="lv" data-p="\$\{(?:la\},\$\{lo|evq\(r\))\}".*?</div>(?=<div class="lk">)',
                  lambda m: '<div class="lv" data-p="${evq(r)}">Estado ao vivo: a consultar…</div>', html)
    html = re.sub(r'<div class="lk">.{0,40}<a href="https://electroverse\.com/map/.*?>Electroverse</a>(?:`\})?',
                  lambda m: '<div class="lk">${evm(r)?\'\':`<a href="https://electroverse.com/map/${evq(r)},17" target="_blank" rel="noopener">Electroverse</a>`}', html)
    html = html.replace("j&&j.evses?'Agora: <b>'+", "j&&j.evses?(j.asof?'Estado das '+evh(j)+', da MOBI.E (este posto não está na Electroverse): <b>':'Agora: <b>')+")
    html = html.replace("(n>1?n+' livres':EST[k][0])+'<small>agora</small>'", "(n>1?n+' livres':EST[k][0])+'<small>'+(evh(j)||'agora')+'</small>'")
    html = html.replace("'pontos livres'} agora.`", "'pontos livres'} ${j[0].asof?'às '+evh(j[0]):'agora'}.`")
    return html.replace("Mostra todos os postos da Electroverse em Portugal;", "Mostra todos os postos da MOBI.E e da Electroverse em Portugal;")


def aplicar_tomadas(html):
    """Rota tomada a tomada: cada paragem usa o preco, a potencia, o custo e o tempo da mesma tomada,
    dentro dos filtros, e a tomada escolhida e confirmada ao vivo (uma avariada nao conta)."""
    if "X.tomar(" in html:
        return html
    i = html.find("async function vivo(stops,lv){")
    j = html.find("function kmDe(", i)
    k = html.find("    if(st.es>0&&stops.length){RT.bad=new Set();")
    m = html.find("    stops.forEach((x,k)=>RT.si[x.i]=k+1);", k)
    trocas = [
        (html[i:j], """// estado ao vivo: guarda as tomadas de cada paragem em RT.fs e devolve os postos todos parados
async function vivo(stops,lv){let j=[];try{j=await getJ('/estado?p='+stops.slice(0,12).map(x=>x.r[12]+','+x.r[13]).join(';'),20000)}catch(e){}
  if(!Array.isArray(j))j=[];
  return stops.filter((x,k)=>{const v=j[k];RT.fs.set(x.i,v&&Array.isArray(v.fichas)?v.fichas:[]);if(!v)return false;const e=v.evses;
    if(e){const ok=(e.AVAILABLE||0)+(e.CHARGING||0);return !ok&&(lv==2||(e.OUTOFORDER||0)>0)}
    return !!v.estado&&(v.estado==='OUTOFORDER'||(lv==2&&v.estado!=='AVAILABLE'&&v.estado!=='CHARGING'))}).map(x=>x.i)}
"""),
        (html[k:m], """    const pares=[];X.tomar(stops,b0,kmPct);
    if(stops.length){RT.bad=new Set();msg('A confirmar o estado das paragens…');
      for(let k=0;k<8;k++){const nv=stops.filter(x=>!RT.fs.has(x.i));if(!nv.length)break;
        const bad=new Set(await vivo(nv,Math.max(1,st.es))),fora=stops.filter(x=>bad.has(x.i)||(x.tk&&X.morta(x.i,x.tk.c)));if(!fora.length)break;
        fora.forEach(x=>{if(bad.has(x.i))RT.bad.add(x.i);pares.push(esc(x.r[0])+(bad.has(x.i)?'':' ('+X.tomN(x.tk.c)+')'))});
        cur=filt();({stops,gap}=pickStops(c.km,first,au));X.tomar(stops,b0,kmPct)}}
"""),
        ("gap:null},trocas=0;", "gap:null};"),
        ("    if(trocas)h+=`<div>${trocas} ${trocas>1?'paragens trocadas por estarem':'paragem trocada por estar'} fora de serviço neste momento.</div>`;",
         "    if(pares.length)h+=`<div>Fora de serviço agora, por isso não contei com: ${pares.join(', ')}.</div>`;"),
        ("RT.bad=null;const c=corr(", "RT.bad=null;RT.fs=new Map();RT.tk={};const c=corr("),
        ("const cs=cur.filter(([r])=>ep(r)!=null&&r[14])", "const cs=cur.filter(([r,i])=>ep(r)!=null&&r[14]&&X.tomadas(r,i).length)"),
        (" · <b>${eur(x.r[7])}/kWh</b>${x.r[9]?' + '+eur(x.r[9])+' ativação':''}${x.r[5]?' · '+esc(x.r[5])+' kW':''}</li>`", "${X.parTxt(x)}</li>`"),
        ("não há postos com estes filtros a menos de", "não há tomadas a funcionar com estes filtros a menos de"),
    ]
    s = html
    for a, b in trocas:
        if min(i, j, k, m) < 0 or s.count(a) != 1:
            print(f"  aviso: rota tomada a tomada nao aplicada (falta o trecho {a[:60]!r}); o resto foi atualizado.")
            return html
        s = s.replace(a, b)
    return s


def aplicar_rota_lista(html):
    """Rota: conta com todos os postos (os filtros do mapa so a pedido), carrega so o necessario
    e mostra na lista e no mapa as paragens e as alternativas."""
    if "X.rotaF(" in html:
        return html
    trocas = [
        ("function filt(){\n", "function filt(){\n  const xr=X.rotaF();if(xr)return xr;\n"),
        ("  const ls=$('ls');\n", "  const ls=$('ls'),xl=X.rotaLs();\n  if(xl&&!RT.todos){ls.innerHTML=xl;return}\n"),
        ("RT.fs=new Map();RT.tk={};", "RT.fs=new Map();RT.tk={};RT.mos=null;RT.alts=[];RT.todos=false;"),
        ("    stops.forEach((x,k)=>RT.si[x.i]=k+1);", "    await X.rotaFim(stops,vivo);cur=filt();\n    stops.forEach((x,k)=>RT.si[x.i]=k+1);"),
        ("${cur.length.toLocaleString('pt-PT')} postos a menos de ${RT.dv} km da rota com os filtros de cima (lista ao lado, por ordem do caminho).",
         "${RT.nt===1?'1 posto':RT.nt.toLocaleString('pt-PT')+' postos'} a menos de ${RT.dv} km do caminho${X.filtrada()?', com os filtros do mapa':''}."),
        ("carregas até ${pc(bc)} e paras antes de baixar de ${pc(bm)}.", "chegas sempre com pelo menos ${pc(bm)} e carregas só o necessário${stops.length?` (no máximo até ${pc(bc)})`:''}."),
        ("let pk=0,pb=b0;stops.forEach(x=>{x.ch=pb-(x.km-pk)/kmPct;pk=x.km;pb=bc});", "const ul=stops[stops.length-1];"),
        ("const fim=pb-(c.km-pk)/kmPct;", "const fim=ul?ul.L-(c.km-ul.km+1.3*ul.off)/kmPct:b0-c.km/kmPct;"),
        (" · km ${Math.round(x.km)}, a ${fkm(x.off)} da rota · chegas com ~${pc(x.ch)}${X.parTxt(x)}", " · km ${Math.round(x.km)}, a ${fkm(x.off)} do caminho${X.parTxt(x)}"),
        ("não há tomadas a funcionar com estes filtros a menos de ${RT.dv} km da rota. Aumenta o desvio, o preço máximo ou a bateria à saída.",
         "não há tomadas a funcionar${X.filtrada()?' com os filtros do mapa':''} a menos de ${RT.dv} km do caminho. Aumenta o desvio ou a bateria à saída${X.filtrada()?', ou desliga «Usar os filtros do mapa»':''}."),
    ]
    s = html
    for a, b in trocas:
        if s.count(a) != 1:
            print(f"  aviso: lista da rota nao aplicada (falta o trecho {a[:60]!r}); o resto foi atualizado.")
            return html
        s = s.replace(a, b)
    return s


def aplicar_rota_cartao(html):
    """Resultado da rota num cartao simples (X.rotaCard)."""
    if "X.rotaCard(" in html:
        return html
    trocas = [
        ("const fim=ul?", "const fim=RT.fim=ul?"),
        ("    msg(h);\n", "    msg(X.rotaCard(h,{stops,car,gap,gm,fim:RT.fim,km:fkm(tot),seg:fin.duration}));\n"),
    ]
    s = html
    for a, b in trocas:
        if s.count(a) != 1:
            print(f"  aviso: cartao da rota nao aplicado (falta o trecho {a[:60]!r}); o resto foi atualizado.")
            return html
        s = s.replace(a, b)
    return s


def aplicar_graficos(html):
    """Bolhas no mapa, simbolo do operador na lista, mapa escuro, Waze e vigia das paragens (Plano B)."""
    if "X.agrupa(on)" in html:
        return html
    trocas = [
        ("  ord.forEach(i=>{const mk=marks[i],v=on.has(i);if(v&&!map.hasLayer(mk))mk.addTo(map);else if(!v&&map.hasLayer(mk))mk.remove()});\n", "  X.agrupa(on);\n"),
        ('<button data-i="${i}"><i style="background:${colorOf(r)}"></i><span class="nm">', '<button data-i="${i}">${X.op(r)}<span class="nm">'),
        ("'Ruas':L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}',{maxZoom:19,attribution:'&copy; Esri, HERE, Garmin, '+OSMA})", "'Ruas':X.ruas(OSMA)"),
        ("{z}/{x}/{y}.png',{maxZoom:19,attribution:OSMA}", "{z}/{x}/{y}.png',{maxZoom:19,className:'xinv',attribution:OSMA}"),
        ("X.rotaCard(h,{stops,", "X.rotaCard(h,{prox:todas[0]||d,para:todas.length,stops,"),
        ("fim:RT.fim,km:fkm(tot),seg:fin.duration}));\n", "fim:RT.fim,km:fkm(tot),seg:fin.duration}));X.pbInicia();\n"),
        ("let {stops,gap}=car?pickStops(c.km,first,au):{stops:[],gap:null};", "let {stops,gap}=car?(RT.fx?X.fixa():pickStops(c.km,first,au)):{stops:[],gap:null};"),
        ("  b.disabled=true;b.textContent='A calcular…';", "  X.pbPara();b.disabled=true;b.textContent='A calcular…';"),
        ("$('rcl').addEventListener('click',()=>{RT.off=", "$('rcl').addEventListener('click',()=>{X.pbPara();RT.off="),
        ("$('rgo').addEventListener('click',rota);\n", "$('rgo').addEventListener('click',rota);window.EVV=vivo;window.EVR=rota;\n"),
    ]
    s = html
    for a, b in trocas:
        if s.count(a) != 1:
            print(f"  aviso: graficos do mapa nao aplicados (falta o trecho {a[:60]!r}); o resto foi atualizado.")
            return html
        s = s.replace(a, b)
    return s


def aplicar_elink(html):
    """Botao Electroverse da ficha: a app so abre o posto com ?extId=..., que vem na resposta de /estado."""
    if "X.evL(" in html:
        return html
    return _rep(html, "if(!x.ok)throw 0;return x.json()}))[0];", "if(!x.ok)throw 0;return x.json()}))[0];X.evL(e.popup,j);")


def aplicar_navegar(html):
    """Ganchos da navegacao dentro do site (Navegar aqui): destinos da rota e leitura das linhas do Valhalla."""
    if "RT.nv={todas,d}" in html:
        return html
    trocas = [
        ("X.pbInicia();", "RT.nv={todas,d};X.pbInicia();"),
        ("window.EVR=rota;", "window.EVR=rota;window.EVP=pdec;"),
        ("render();map.fitBounds(line.getBounds().pad(.08));", "render();if(!document.documentElement.dataset.nav)map.fitBounds(line.getBounds().pad(.08));"),
    ]
    s = html
    for a, b in trocas:
        if s.count(a) != 1:
            print(f"  aviso: navegacao nao aplicada (falta o trecho {a[:60]!r}); o resto foi atualizado.")
            return html
        s = s.replace(a, b)
    return s


def aplicar_portagens(s):
    """Caixa 'Evitar portagens' no painel da rota: com ela marcada, a rota vem do Valhalla (use_tolls=0)."""
    if 'id="rtol"' in s:
        return s
    def R(a,b):
        nonlocal s
        c=s.count(a)
        assert c==1,(a[:70],c)
        s=s.replace(a,b)
    i=s.find('<div id="rvs"'); end=s.find('</div>',i)+len('</div>')
    s=s[:end]+'\n  <label class="ck"><input type="checkbox" id="rtol"> Evitar portagens</label>'+s[end:]
    R("base=await osrm([o,...vias,d])","base=await rotaR([o,...vias,d])")
    R("fin=await osrm([o,...todas,d])","fin=await rotaR([o,...todas,d])")
    R("async function rota(){",
      "function pdec(s){let i=0,la=0,lo=0,out=[];while(i<s.length){let b,sh=0,r=0;do{b=s.charCodeAt(i++)-63;r|=(b&31)<<sh;sh+=5}while(b>=32);la+=(r&1)?~(r>>1):(r>>1);sh=0;r=0;do{b=s.charCodeAt(i++)-63;r|=(b&31)<<sh;sh+=5}while(b>=32);lo+=(r&1)?~(r>>1):(r>>1);out.push([lo/1e6,la/1e6])}return out}\n"
      "async function rotaR(pts){\n"
      "  const t=$('rtol');if(!t||!t.checked)return osrm(pts);\n"
      "  const ac=new AbortController(),tm=setTimeout(()=>ac.abort(),25000);\n"
      "  try{const r=await fetch('https://valhalla1.openstreetmap.de/route',{method:'POST',headers:{'content-type':'application/json'},signal:ac.signal,body:JSON.stringify({locations:pts.map(p=>({lon:+p.lon,lat:+p.lat})),costing:'auto',costing_options:{auto:{use_tolls:0}},directions_options:{units:'km'}})});\n"
      "    if(!r.ok)throw new Error('HTTP '+r.status);const j=await r.json();if(!j.trip)throw new Error('sem rota');\n"
      "    let co=[],km=0,sec=0;for(const leg of j.trip.legs){const pl=pdec(leg.shape);co=co.concat(co.length?pl.slice(1):pl);km+=leg.summary.length;sec+=leg.summary.time}\n"
      "    return {distance:km*1000,duration:sec,geometry:{type:'LineString',coordinates:co}}}\n"
      "  catch(e){console.error(e);return osrm(pts)}\n"
      "  finally{clearTimeout(tm)}\n"
      "}\n"
      "async function rota(){")
    return s

def aplicar_altitude(s):
    """Subidas e descidas: a altitude (Valhalla /height) só muda a energia e a bateria. Os km mostrados continuam reais."""
    if 'altRota(' in s:
        return s
    def R(a, b):
        nonlocal s
        c = s.count(a)
        assert c == 1, (a[:70], c)
        s = s.replace(a, b)
    R("async function rota(){", r"""async function altRota(base,car,csm){
  const co=base.geometry.coordinates,n=co.length;if(n<2)return null;
  const cum=[0];for(let i=1;i<n;i++){const a=co[i-1],b=co[i];const dy=(b[1]-a[1])*110.574,dx=(b[0]-a[0])*111.32*Math.cos(a[1]*Math.PI/180);cum.push(cum[i-1]+Math.hypot(dx,dy))}
  const tot=cum[n-1];if(tot<5)return null;
  const step=Math.max(2,tot/150),idx=[0];let nx=step;for(let i=1;i<n-1;i++)if(cum[i]>=nx){idx.push(i);nx+=step}idx.push(n-1);
  const ac=new AbortController(),tm=setTimeout(()=>ac.abort(),20000);let j;
  try{const r=await fetch('https://valhalla1.openstreetmap.de/height',{method:'POST',headers:{'content-type':'application/json'},signal:ac.signal,body:JSON.stringify({range:false,shape:idx.map(i=>({lat:co[i][1],lon:co[i][0]}))})});if(!r.ok)throw new Error('HTTP '+r.status);j=await r.json()}
  finally{clearTimeout(tm)}
  const hs=j&&j.height;if(!hs||hs.length!==idx.length)return null;
  const kg=car.kg||1800,ekm=csm/100,effc=[0];let up=0,down=0,kwh=0;
  for(let q=1;q<idx.length;q++){const sg=cum[idx[q]]-cum[idx[q-1]],dh=hs[q]-hs[q-1];
    const e=dh>0?kg*9.81*dh/3.6e6/0.9:-0.6*kg*9.81*(-dh)/3.6e6;if(dh>0)up+=dh;else down-=dh;kwh+=e;
    effc.push(effc[q-1]+Math.max(0.2*sg,sg+e/ekm))}
  const L=effc.length-1;
  const eff=k=>{if(k<=0)return k;if(k>=tot)return effc[L]+(k-tot);let lo=0,hi=L;while(hi-lo>1){const m=(lo+hi)>>1;if(cum[idx[m]]<=k)lo=m;else hi=m}
    const d=cum[idx[hi]]-cum[idx[lo]];const f=d>0?(k-cum[idx[lo]])/d:0;return effc[lo]+(effc[hi]-effc[lo])*f};
  const real=e=>{if(e<=0)return e;if(e>=effc[L])return tot+(e-effc[L]);let lo=0,hi=L;while(hi-lo>1){const m=(lo+hi)>>1;if(effc[m]<=e)lo=m;else hi=m}
    const d=effc[hi]-effc[lo];const f=d>0?(e-effc[lo])/d:0;return cum[idx[lo]]+f*(cum[idx[hi]]-cum[idx[lo]])};
  return {eff,real,up:Math.round(up),down:Math.round(down),kwh,tot}
}
async function rota(){""")
    R("    let {stops,gap}=car?(RT.fx?X.fixa():pickStops(c.km,first,au)):{stops:[],gap:null};",
      """    RT.ef=k=>k;RT.rl=k=>k;c.ef=c.km;
    let alt=null;try{alt=car?await altRota(base,{kwh:car.kwh,kg:$('rcar').value==='ford'?2400:1800},csm):null}catch(e){console.error(e)}
    if(alt){RT.ef=alt.eff;RT.rl=alt.real;c.ef=alt.eff(c.km)}
    let {stops,gap}=car?(RT.fx?X.fixa():pickStops(c.ef,first,au)):{stops:[],gap:null};""")
    R("        cur=filt();({stops,gap}=pickStops(c.km,first,au));X.tomar(stops,b0,kmPct)}}",
      "        cur=filt();({stops,gap}=pickStops(c.ef,first,au));X.tomar(stops,b0,kmPct)}}")
    R("km:kmDe(v,base)})", "km:alt?alt.eff(kmDe(v,base)):kmDe(v,base)})")
    R("      const fim=RT.fim=ul?ul.L-(c.km-ul.km+1.3*ul.off)/kmPct:b0-c.km/kmPct;",
      "      const fim=RT.fim=ul?ul.L-(c.ef-ul.km+1.3*ul.off)/kmPct:b0-c.ef/kmPct;")
    R("    let h=`<b>${fkm(tot)}</b>, cerca de ${fdur(fin.duration)} sem contar as paragens`;",
      "    let h=`<b>${fkm(tot)}</b>, cerca de ${fdur(fin.duration)} sem contar as paragens`;\n"
      "    if(alt)h+=`<div>Subidas ${alt.up} m e descidas ${alt.down} m: ${alt.kwh>=0?'+':'−'}${Math.abs(alt.kwh).toFixed(1)} kWh na bateria (estimativa: massa ${$('rcar').value==='ford'?'2400':'1800'} kg, 90 % no motor nas subidas, 60 % recuperado nas descidas). Só afeta a bateria, não os km.</div>`;")
    R("    if(stops.length)h+='<ol>'+stops.map(x=>`<li><button data-s=\"${x.i}\">${esc(x.r[0])}</button> · ${esc(x.r[3])} · km ${Math.round(x.km)}",
      "    if(stops.length)h+='<ol>'+stops.map(x=>`<li><button data-s=\"${x.i}\">${esc(x.r[0])}</button> · ${esc(x.r[3])} · km ${Math.round(RT.rl(x.km))}")
    R("Entre o km ${Math.round(gap[0])} e o km ${Math.round(gap[1])}",
      "Entre o km ${Math.round(RT.rl(gap[0]))} e o km ${Math.round(RT.rl(gap[1]))}")
    R("ps.map((x,k)=>`<div class=\"xrcp\">", "ps.map((x,k)=>`<div class=\"xrcp\">")
    R("<small>${esc(x.r[3])} · km ${Math.round(x.km)}, a ${fk(x.off)} do caminho</small>",
      "<small>${esc(x.r[3])} · km ${Math.round(RT.rl(x.km))}, a ${fk(x.off)} do caminho</small>")
    R("({r,i,km:RT.at[i],off:RT.off[i],sc:", "({r,i,km:RT.ef(RT.at[i]),off:RT.off[i],sc:")
    R("({r,i,km:RT.at[i],off:RT.off[i],cs:", "({r,i,km:RT.ef(RT.at[i]),off:RT.off[i],cs:")
    return s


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
<div class="mudb"><details class="xsec" id="nov"><summary><span>Postos novos</span><em></em></summary><div class="xsb"></div></details><label>Dia <select id="mudd" aria-label="Dia das mudanças"></select></label> <small>Toca num posto para o ver no mapa.</small><div id="mudl"></div></div></details><!--/mud-->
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
  const gr=(g,t,ab)=>G[g].length?`<details class="xsec" ${ab?'open':''}><summary><span>${t}</span><em>${G[g].length}</em></summary><div class="xsb"><ul>${G[g].map(c=>item(c,g)).join('')}</ul></div></details>`:'';
  $('mudl').innerHTML=rows.length?gr('b','Mais baratos')+gr('c','Mais caros')+gr('n','Novos com preço')+gr('s','Saíram ou sem preço'):'<p>Sem mudanças neste dia.</p>';
  return G;
}
// sem historico.csv fica só a lista dos postos novos
function mudSem(){for(const e of [$('mudd').parentNode,$('mudl')])e.hidden=true}
fetch('historico.csv',{cache:'no-cache'}).then(x=>x.ok?x.text():'').then(t=>{
  MUD.L=t.replace(/^\uFEFF/,'').split(/\r?\n/).slice(1).filter(Boolean).map(mcsv);
  const D=[...new Set(MUD.L.map(c=>c[0]))].sort().reverse();
  if(!D.length){mudSem();return}
  MUD.d=D[0];
  $('mudd').innerHTML=D.map(d=>`<option value="${d}">${mfd(d)}</option>`).join('');
  $('mudd').addEventListener('change',e=>{MUD.d=e.target.value;mudRender()});
  const G=mudRender();
  $('muds').textContent=`· ${mfd(D[0])}: ${G.b.length} mais baratos, ${G.c.length} mais caros, ${G.n.length} novos`;
  if(/^#(mudancas|novos)$/.test(location.hash)){$('mud').open=true;$('mud').scrollIntoView()}
}).catch(mudSem);
$('mudl').addEventListener('click',e=>{const b=e.target.closest('button[data-mi]');if(!b)return;const mk=marks[+b.dataset.mi];if(!mk)return;if(!map.hasLayer(mk))mk.addTo(map);window.XMAPA&&XMAPA();map.setView(mk.getLatLng(),15);mk.openPopup();if(innerWidth<=900)$('map').scrollIntoView({behavior:'smooth',block:'start'})});
// postos novos: o mesmo resumo que chega ao telemóvel às 08:00 (novos.json, de postos_mobie.py)
let NOV=[];
fetch('novos.json',{cache:'no-cache'}).then(x=>x.ok?x.json():null).then(j=>{
  const el=$('nov'),D=j&&j.dias||[];if(!el)return;
  const pn=n=>n?n+(n===1?' posto novo':' postos novos'):'nenhum';
  const li=x=>{NOV.push(x);return `<li><button data-nv="${NOV.length-1}"><b>${esc(x[1])}</b> · ${esc(x[0])}${x[2]&&!x[1].includes(x[2])?' · '+esc(x[2]):''}</button><span class="mpr">${esc(x[3])}</span></li>`};
  el.querySelector('em').textContent=D.length?`${mfd(D[0].dia)}: ${pn(D[0].novos.length)}`:'';
  el.querySelector('.xsb').innerHTML=(D.length?D.map(d=>`<h4>${mfd(d.dia)}: ${pn(d.novos.length)}</h4>`+(d.novos.length?`<ul>${d.novos.map(li).join('')}</ul>`:'')+
    (d.mais.length?`<p>Já existiam e ganharam tomadas:</p><ul>${d.mais.map(li).join('')}</ul>`:'')+(d.nota?`<p>${esc(d.nota)}</p>`:'')).join(''):'<p>O primeiro resumo ainda não saiu.</p>')+
    '<p>Sai todos os dias às 08:00 e conta as 24 horas anteriores. Ficam aqui os últimos 30 dias.</p>';
  if(location.hash==='#novos')el.open=true;
}).catch(()=>{});
$('nov').addEventListener('click',e=>{const b=e.target.closest('button[data-nv]');if(!b)return;const x=NOV[+b.dataset.nv];let bi=-1,bd=.003;
  P.forEach((r,i)=>{const d=Math.abs(r[12]-x[4])+Math.abs(r[13]-x[5])+(r[0]===x[1]?0:.001);if(d<bd){bd=d;bi=i}});const mk=marks[bi];
  window.XMAPA&&XMAPA();if(!mk){map.setView([x[4],x[5]],16);return}
  if(!map.hasLayer(mk))mk.addTo(map);map.setView(mk.getLatLng(),16);mk.openPopup();if(innerWidth<=900)$('map').scrollIntoView({behavior:'smooth',block:'start'})});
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
  <button type="button" class="xfav" id="xfav" aria-label="Favoritos" aria-pressed="false">★<em class="xfw"> Favoritos</em> <span id="xfn">0</span></button>
  <label class="rg">Ordenar <select id="xord" aria-label="Ordenar a lista"><option value="p">Preço do kWh</option><option value="c">Custo do carregamento</option><option value="d">Mais perto de mim</option></select></label>
  <span class="xcf" role="group" aria-label="Carregamento para o custo estimado">⚡ <select id="xcar" aria-label="Carro"><option value="ford">Ford Explorer EV</option><option value="kia">Kia e-Niro 2019</option><option value="out">Outro carro</option></select> de <input type="number" id="xsa" min="0" max="99" step="5" inputmode="numeric" aria-label="Bateria ao chegar (%)"> a <input type="number" id="xsb" min="1" max="100" step="5" inputmode="numeric" aria-label="Carregar até (%)"> %</span>
  <details class="xop xcfp" id="xcfp"><summary title="Preço em casa e perdas de carregamento">⚙️ Casa e perdas</summary><div class="xopp"><b>🏠 Carregar em casa: <span class="xlcn2"></span></b><small>Cada carro tem o seu preço, carregador e perdas. </small><label>Preço <input type="number" id="xhp" min="0" max="2" step="0.005" inputmode="decimal"> €/kWh</label><label>Potência do carregador <input type="number" id="xhk" min="1" max="22" step="0.1" inputmode="decimal"> kW</label><b>Perdas do <span id="xlcn"></span></b><small>Energia que se perde entre a rede e a bateria, por velocidade de carga. </small><div id="xll"></div><button type="button" id="xlr">Repor valores típicos</button></div></details>
  <button type="button" class="xfav" id="xinst" hidden>📲 Instalar app</button>
  <!--/xf-->"""
X_HTML_R = """<!--xr--><span class="xrt"><label class="rg">Paragens <select id="xpm" aria-label="Como escolher as paragens"><option value="c">Mais barato no total</option><option value="p">Mais perto da rota</option></select></label><label class="ck"><input type="checkbox" id="xrff"> Usar os filtros do mapa</label><label class="rg">O teu tempo vale <input type="number" id="xtv" min="0" max="100" step="1" inputmode="decimal" aria-label="Valor do tempo em euros por hora"> €/h</label><select id="xrs" aria-label="Rotas guardadas"><option value="">Rotas guardadas</option></select><button type="button" id="xrsv" class="cl">☆ Guardar rota</button><button type="button" id="xrdl" class="cl" title="Apagar a rota escolhida" aria-label="Apagar a rota escolhida" hidden>🗑</button><button type="button" id="xrsh" class="cl">📤 Partilhar rota</button><button type="button" id="xwxb" class="cl">🌦️ Ajustar ao tempo</button><small id="xwxm" class="xwxm"></small><span class="xvlb"><label><input type="checkbox" id="xvl"> 🛣️ <b>Viagem longa</b></label> <label>só postos de <input type="number" id="xvlk" min="22" max="400" step="10" inputmode="numeric" aria-label="Potência mínima em kW"> kW ou mais</label> <small id="xvlm"></small></span></span><!--/xr-->"""
X_ALERTAS = """<!--xal--><details class="rt" id="xal"><summary>⭐ Alertas dos favoritos <small id="xals"></small></summary><div class="xalb">
<h4>Os teus favoritos</h4><details class="xaj"><summary>Quando é que recebo um aviso?</summary><p>Avisos no telemóvel (app ntfy, o mesmo tópico das mudanças de preço) para os teus favoritos: sempre que o preço sobe (o preço mais baixo ou o de qualquer ficha: kWh, ativação ou minuto, comparado com a recolha anterior), quando desce abaixo do limite que escolheres e quando o posto fica fora de serviço (ou volta a funcionar), quando fica livre (se marcares «Quando ficar livre»; o estado é lido de 3 em 3 horas).</p></details>
<div id="xall"></div>
<details class="xsec" data-sk="al1"><summary><span>Favorito demasiado caro</span><em></em></summary><div class="xsb"><div id="xlmx"><p><label><input type="checkbox" id="xlmo"> Avisar no telemóvel quando um favorito passar de</label> <input type="number" id="xlmv" min="0" max="2" step="0.01" inputmode="decimal"> €/kWh</p><small id="xlms"></small></div></div></details>
<details class="xsec" data-sk="al2"><summary><span>Preço baixo perto de mim</span><em></em></summary><div class="xsb"><div id="xnbx"><p class="xlgh"><label class="ck"><input type="checkbox" id="xnbo"> Avisar</label> quando um posto novo ou que baixou ficar abaixo de <input type="number" id="xnbl" min="0" max="1" step="0.01" inputmode="decimal"> €/kWh a menos de <input type="number" id="xnbr" min="1" max="200" step="1" inputmode="numeric"> km de <span id="xnbs"></span> <button type="button" id="xnbg" class="cl">📍 Usar a minha localização</button></p><p class="xlgh"><label class="ck"><input type="checkbox" id="xdiao"> 💶 Todos os dias, o posto mais barato</label> a menos de <input type="number" id="xdiar" min="1" max="100" step="1" inputmode="numeric"> km do mesmo local, com o custo para o carro escolhido em Mais › Preços (a notificação de cada dia substitui a do dia anterior).</p><small>Os avisos chegam no telemóvel depois da recolha diária de preços. Precisam da sincronização ligada (Mais › Definições) e do segredo SYNC_CODE no GitHub.</small></div></div></details>
<details class="xaj"><summary>Avisos sem a sincronização (ficheiro alertas.csv)</summary><p><button type="button" id="xalc" class="cl">📋 Copiar alertas.csv</button> <small id="xalm"></small></p><textarea id="xalt" hidden rows="5" aria-label="Conteúdo do alertas.csv"></textarea>
<p class="xalh"><b>Com a sincronização ligada (Mais › Definições) e o segredo SYNC_CODE no GitHub, não precisas de mais nada.</b> Sem isso: no GitHub abre o ficheiro <b>alertas.csv</b> (na primeira vez: Add file &gt; Create new file, com esse nome), apaga o que lá estiver, cola e carrega em Commit changes. Repete quando mudares os favoritos ou os limites: os favoritos ficam neste browser e o GitHub só vê o que colares lá.</p></details></div></details><!--/xal-->
"""
X_LOG = """<!--xlg--><details class="rt" id="xsyp"><summary>☁️ Guardar no site <small id="xsys"></small></summary><div class="xalb">
<h4>Aspeto</h4><p class="xlgh" id="xasp"></p>
<details class="xsec" data-sk="sinc"><summary><span>Sincronizar entre aparelhos</span><em></em></summary><div class="xsb"><p>Usa o mesmo código no PC e no telemóvel para teres tudo igual nos dois. Guarda-o num sítio seguro: quem o tiver vê e muda os teus dados.</p>
<p class="xlgh"><label>Código pessoal <input type="text" id="xsyc" autocomplete="off" spellcheck="false" style="width:16em"></label> <button type="button" id="xsyg" class="cl">Gerar código</button> <button type="button" id="xsyl" class="go">Ligar</button> <button type="button" id="xsyd" class="cl" hidden>Desligar neste aparelho</button></p></div></details>
<details class="xsec" data-sk="copia"><summary><span>Cópia de segurança</span><em></em></summary><div class="xsb"><p>Guarda todos os teus dados num ficheiro, ou repõe-os noutro aparelho.</p>
<p><button type="button" id="xbkg" class="go">Guardar cópia</button> <label class="cl xlgil">Repor de um ficheiro <input type="file" id="xbki" accept=".json,application/json" hidden></label></p><p id="xbkm" class="xalh"></p></div></details>
<details class="xsec" data-sk="ntfy"><summary><span>Ligar os avisos do telemóvel</span><em></em></summary><div class="xsb"><p>Só é preciso uma vez. Para os avisos usarem estes favoritos e limites, põe o mesmo código no GitHub: Settings &gt; Secrets and variables &gt; Actions &gt; New repository secret, com o nome SYNC_CODE.</p></div></details></div></details>
<details class="rt" id="xcarp"><summary>🚗 O meu carro</summary><div class="xalb">
<p class="xlgh xhd"><label>Carro <select id="xcck"><option value="kia">Kia e-Niro</option><option value="ford">Ford Explorer</option></select></label></p>
<div class="xsub" data-p="xcarp"><button type="button" data-t="cus"><i>💰</i> Custos</button><button type="button" data-t="km"><i>📏</i> Km</button><button type="button" data-t="pou"><i>🌱</i> Poupança</button><button type="button" data-t="man"><i>🛠️</i> Manutenção</button></div>
<div data-s="cus"><div id="xctl"></div>
<details class="xsec" data-sk="dt"><summary><span>Seguro, IUC e inspeção</span><em></em></summary><div class="xsb"><div id="xdtx"><div id="xdtl"></div><small>Repetem-se todos os anos. Recebes um aviso no telemóvel 30, 7 e 1 dia antes e no próprio dia, com a sincronização ligada (Mais › Definições).</small></div></div></details>
<details class="xsec" data-sk="aq"><summary><span>Compra do carro</span><em></em></summary><div class="xsb"><p class="xlgh xhd xcp"><label>Tenho o carro desde <input type="month" id="xpam"></label> <label>Km nessa altura <input type="number" id="xpak" min="0" step="1" inputmode="numeric" placeholder="0"></label></p><div id="xaql"></div></div></details>
</div>
<div data-s="km"><p class="xlgh xhd"><label>Conta-quilómetros hoje <input type="number" id="xodo" min="0" step="1" inputmode="numeric" placeholder="km"></label></p>
<h4>Km por mês</h4><div id="xkgl"></div>
</div>
<div data-s="pou"><div id="xpal"></div>
<details class="xsec" data-sk="wb"><summary><span>Carregador em casa</span><em></em></summary><div class="xsb"><div id="xwbl"></div></div></details>
</div>
<div data-s="man"><div id="xmtx"><div id="xmtl"></div></div>
<h4>Faturas</h4><details class="xnovo" id="xmfn"><summary>Adicionar fatura</summary><div id="xmff" class="xlge"><input type="date" id="xmfd"><input type="number" id="xmfk" min="0" step="1" inputmode="numeric" placeholder="km"><select id="xmft"><option value="rev">Revisão</option><option value="pn">Pneus novos</option><option value="rot">Rodar pneus</option><option value="out" selected>Outra</option></select><input type="text" id="xmfx" placeholder="Descrição (oficina, o que foi feito)"><input type="number" id="xmfc" min="0" step="0.01" inputmode="decimal" placeholder="€"><label class="cl xlgil">📷 Foto <input type="file" id="xmfi" accept="image/*" hidden></label><button type="button" id="xmfs" class="go">Guardar fatura</button><small id="xmfm"></small></div></details><div id="xmfl"></div>
</div>
</div></details>
<details class="rt" id="xlgp"><summary>📒 Os meus carregamentos <small id="xlgs"></small></summary><div class="xalb">
<div class="xsub" data-p="xlgp"><button type="button" data-t="reg"><i>📋</i> Registos</button><button type="button" data-t="mes"><i>📅</i> Por mês</button><button type="button" data-t="ana"><i>📊</i> Análises</button><button type="button" data-t="imp"><i>📂</i> Ficheiros</button></div>
<div data-s="reg"><details class="xnovo" id="xnovo"><summary>Registar carregamento em casa</summary><p class="xlgh xhd"><label>Data <input type="datetime-local" id="xlgcd"></label> <label>Carro <select id="xlgcr"><option value="kia">Kia e-Niro</option><option value="ford">Ford Explorer</option><option value="out">Outro carro</option></select></label> <label>km <input type="number" id="xlgckm" min="0" step="1" inputmode="numeric" placeholder="opcional" style="width:7em"></label> <label>kWh <input type="number" id="xlgck" min="0" step="0.1" inputmode="decimal"></label> <label class="ck"><input type="checkbox" id="xlgcso"> ☀️ Solar (custo 0)</label> <label>Custo € <input type="number" id="xlgcc" min="0" step="0.01" inputmode="decimal" placeholder="automático"></label> <button type="button" id="xlgcs" class="go">Registar</button></p></details>
</div>
<div id="xlgl"></div>
<div data-s="reg"><details class="xaj"><summary>Como funciona</summary><p>Regista cada carregamento num posto (botão ⚡ Carreguei aqui, no posto: só pede os kWh) ou em casa (aqui; marca ☀️ Solar para a energia dos painéis, a custo 0), sempre com o carro. Se escreveres os km de cada carro em cada mês (🚗 Carro › 📏 Km), o site calcula o consumo, a autonomia e o custo por km reais. Fica guardado neste browser e, se ligares a sincronização em Mais › Definições, também no site; podes ainda exportar para CSV. O resumo de cada mês mostra a poupança fora de casa: quanto pagarias pela mesma energia em casa (Mais › Preços) menos o que pagaste fora. Pode ser positiva ou negativa.</p></details>
</div>
<div data-s="imp"><div id="xrecb"><h4>Recibos dos postos</h4><p>Lê os recibos em PDF da Electroverse, Atlante, EDP, Continente e Moeve. Nada se repete.</p>
<p><label class="go xlgil">Escolher recibos PDF <input type="file" id="xrecf" accept="application/pdf,.pdf" multiple hidden></label> <small id="xrecm" role="status"></small></p>
<div id="xrecv"></div></div>
<details class="xsec" data-sk="imp0"><summary><span>Onde estão os recibos?</span><em></em></summary><div class="xsb"><p><b>Electroverse:</b> não chegam por email. Na app, abre o carregamento, partilha o recibo e escolhe <b>Xixaro</b> (precisas de ter este site instalado no telemóvel). Também podes guardar o PDF e escolhê-lo aqui.</p><p><b>Atlante, EDP, Continente e Moeve:</b> chegam por email. Abre o anexo e partilha-o da mesma forma.</p><p><small>Os PDF são lidos só no teu aparelho. Os carregamentos que já escreveste à mão juntam-se aos do recibo.</small></p></div></details>
<div id="xsch"><h4>Carregador de casa</h4><p>Importa o histórico do Schneider uma vez por mês. Nada se repete.</p>
<p><label class="go xlgil">Escolher o ficheiro CSV <input type="file" id="xschf" accept=".csv,.txt,text/csv" hidden></label> <small id="xschm"></small></p>
<div id="xschv"></div></div>
<details class="xsec" data-sk="imp1"><summary><span>Onde está o ficheiro?</span><em></em></summary><div class="xsb"><p>Na app <b>Wiser Home</b>: Controlo › Todos › EVlink Home Smart › Histórico › ícone de transferir. A app só exporta os últimos 30 dias. Os carregamentos que escreveste à mão juntam-se aos do ficheiro.</p></div></details>
<details class="xsec" data-sk="imp2"><summary><span>Exportar para Excel</span><em></em></summary><div class="xsb"><p><button type="button" id="xxls" class="go">Exportar tudo para Excel</button></p><p><small>Um separador por carro, o resumo por mês (km, energia, custos), a manutenção e as datas.</small></p></div></details>
<details class="xsec" data-sk="imp3"><summary><span>CSV dos carregamentos</span><em></em></summary><div class="xsb"><p><button type="button" id="xlge" class="cl">Exportar CSV</button> <label class="cl xlgil">Importar CSV <input type="file" id="xlgi" accept=".csv,text/csv" hidden></label></p></div></details></div></div></details>
<div id="xmc" hidden role="dialog" aria-label="Modo carro"><div class="xmch"><div><b>Modo carro</b><span id="xmcs"></span></div><button type="button" id="xmcx" aria-label="Sair do modo carro">✕</button></div><div id="xmcl"></div><p class="xmcm">Não mexas no telemóvel a conduzir: pede a quem vai contigo ou para o carro.</p></div><!--/xlg-->
"""
X_MCB = """<!--xmcb--><button type="button" id="xmcb" class="xmcbt">🚗 Modo carro</button><!--/xmcb-->"""
X_PWA = """<!--xpwa--><link href="https://fonts.googleapis.com/css2?family=Figtree:wght@400;500;600;700;800&family=Outfit:wght@500;600;700&display=swap" rel="stylesheet"><link rel="icon" href="icon-192.png"><link rel="manifest" href="manifest.webmanifest" crossorigin="use-credentials"><meta name="theme-color" content="#063a52"><link rel="apple-touch-icon" href="icon-192.png"><meta name="apple-mobile-web-app-capable" content="yes"><!--/xpwa-->"""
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
#xver{position:fixed;width:max-content;box-sizing:border-box;left:50%;bottom:16px;transform:translateX(-50%);z-index:3000;display:flex;gap:12px;align-items:center;padding:10px 14px;border-radius:12px;background:var(--p);color:#fff;font-size:15px;box-shadow:0 6px 20px #0006;max-width:calc(100vw - 32px)}#xver button{flex:none;width:auto;min-width:max-content;min-height:40px;padding:0 14px;border:0;border-radius:8px;background:#fff;color:#111;font:inherit;font-weight:700;cursor:pointer}#xord{width:auto}header #tm{margin-left:0!important}.xlgm{border-bottom:1px solid var(--line)}.xlgm>summary{cursor:pointer;padding:8px 0;font-size:15px}.xlgm .xlgu{margin-bottom:8px}.xlgu button[data-ed]{margin-left:10px}.xlgu .xdel{color:#cf222e;font-weight:700}.xlge{display:flex!important;flex-wrap:wrap;gap:8px;align-items:center;background:var(--card);padding:8px!important;border-radius:8px}.xlge input{min-height:38px;font:inherit;font-size:14px}.xlge input[type=number]{width:6em}.xlge input[type=text]{width:12em}.xlge .go,.xlge .cl{all:revert;min-height:38px;padding:0 14px;font:inherit;border-radius:8px;cursor:pointer}.xlge .go{background:var(--p);color:#fff;border:0}.xrm{padding:10px 12px;margin:0 0 10px;border:1px solid var(--line);border-radius:12px;background:var(--card);font-size:14px;line-height:1.5}.xrm .xrt{display:block;font-size:16px;margin-bottom:4px}.xrm ul{margin:2px 0 6px;padding-left:20px}.xsrch{position:relative;flex:1 1 240px;max-width:420px}.xsrch input{width:100%;min-height:44px;font:inherit;font-size:15px;padding:0 12px;border:1.5px solid var(--bd);border-radius:22px;background:var(--bg);color:var(--ink);box-sizing:border-box}.xsr{position:absolute;z-index:1300;top:48px;left:0;right:0;max-height:60vh;overflow-y:auto;background:var(--bg);border:1.5px solid var(--bd);border-radius:12px;box-shadow:0 8px 24px #0003}.xsr[hidden]{display:none}.xsr button{display:block;width:100%;text-align:left;padding:8px 12px;border:0;border-bottom:1px solid var(--line);background:none;color:var(--ink);font:inherit;font-size:14px;cursor:pointer}.xsr button:hover,.xsr button:focus{background:var(--card)}.xsr small{color:var(--mute)}.xsr p{margin:8px 12px}.xshb{width:100%;min-height:40px;margin:0 0 8px;font:inherit;font-size:14px;font-weight:600;border:1.5px solid var(--bd);border-radius:8px;background:var(--bg);color:var(--ink);cursor:pointer}.xshw{margin:-4px 0 8px;font-size:13px}.xsht{width:100%;font:inherit;font-size:12px}.xnbx{margin:10px 0;padding:8px 10px;border:1px solid var(--line);border-radius:10px}.xnbx input[type=number]{width:5em;min-height:36px}.xnbx small,#xnbs{color:var(--mute);font-size:13px}#xwbc{width:6.5em}html[data-letra=g] body{font-size:18px}html[data-letra=g] header,html[data-letra=g] .xnav,html[data-letra=g] .xq,html[data-letra=g] .xarea,html[data-letra=g] #ls,html[data-letra=g] .leaflet-popup-content{zoom:1.15}#xaa[aria-pressed=true]{font-weight:800}#xsch label.go{min-height:44px;padding:0 18px;display:inline-flex;align-items:center;border-radius:10px;background:var(--p);color:#fff;font-weight:700;cursor:pointer}#xschv select{min-height:38px;font:inherit;max-width:14em}#xsolk,#xsolp{width:5em}.xkmd{all:unset;cursor:pointer;color:var(--mute);margin-left:2px}#xkmm{min-height:36px;font:inherit}.xkmr input{width:6.5em;min-height:34px;font:inherit}#xdtl .xdtc{width:8em}.xano{padding:10px 12px;border-radius:12px;background:linear-gradient(135deg,#1f6feb22,#1a7f3722);border:1px solid var(--line);font-size:15px}.xano p{margin:4px 0}#xanos{min-height:40px;margin-top:8px;padding:0 14px;font:inherit;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.xwat{width:100%;min-height:40px;margin:0 0 8px;font:inherit;font-size:14px;font-weight:600;border:1.5px solid #1a7f37;border-radius:8px;background:var(--bg);color:var(--ink);cursor:pointer}.xwxm{display:block;flex-basis:100%;font-size:13px}#xdiar{width:4.5em;min-height:36px}#xdtl input[type=date]{min-height:36px;font:inherit}#xdtl input[type=number]{width:5.5em;min-height:36px}#xdtl td{padding:4px 6px}#xdtl p{margin:8px 0 4px}#xcarp input[type=number]{width:6.5em;min-height:36px;font:inherit}#xcarp input[type=month],#xcarp select{min-height:36px;font:inherit}#xmtl td,#xctl td{padding:5px 8px;vertical-align:top}.xmtok{min-height:36px!important;padding:0 10px!important;font-size:13px!important}#xmff{margin:6px 0}#xmfx{flex:1 1 14em}.xmfimg{flex-basis:100%;max-width:100%;border-radius:8px;margin-top:6px}#xlmv{width:5em;min-height:36px}#xcarp h4{margin:14px 0 6px}.xkgg{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px;max-width:640px}.xkgg label{display:flex;align-items:center;justify-content:space-between;gap:6px}.xkgg input{width:6em!important}#xkgl button{min-width:44px}#xaql label,#xwbl label,#xpal label{display:inline-flex;align-items:center;gap:6px;margin:3px 10px 3px 0;white-space:nowrap}.xvlb{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;flex-basis:100%;padding:6px 10px;border:1.5px dashed var(--bd);border-radius:10px}.xvlb input[type=number]{width:5em;min-height:36px}.xvlb small{flex-basis:100%;color:var(--mute)}.xrc{padding:4px 0 6px;border-bottom:1px dashed var(--line)}.xrc:last-of-type{border-bottom:0}.xcons p{margin:4px 0}.xcons .cl{min-height:34px;padding:0 10px;font:inherit;font-size:13px;border:1.5px solid var(--bd);border-radius:8px;background:var(--bg);color:var(--ink);cursor:pointer}.xfuel input[type=number]{width:5.5em}.xlgv{font-size:14px;min-height:1.3em}.xlgx summary{cursor:pointer;color:var(--mute);font-size:13px}.xlgx label{margin-top:5px}.xlge select{min-height:38px;font:inherit}.xrp{font-size:16px;margin:2px 0 4px}.xrp .xmenos{color:#1a7f37}.xrp .xmais{color:#cf222e}#xlgl details.xlgm>summary{background:none!important;color:var(--ink)!important;border:0!important;border-radius:0!important;font-weight:400}.xrtot{border-top:1px solid var(--line);padding-top:4px;margin-top:4px}.xtw{overflow-x:auto}.xtw th{font-size:12px;vertical-align:bottom}.xtw th small{font-weight:400;color:var(--mute)}.xtw td,.xtw th{white-space:nowrap;padding:6px 8px}#xref{width:5.5em}.xin>summary{display:none!important}.xnav{display:flex;gap:6px;padding:0 max(3vw,14px) 8px;overflow-x:auto;scrollbar-width:thin}.xnav button{flex:none;min-height:44px;padding:0 14px;border:1.5px solid var(--bd);border-radius:22px;background:var(--bg);color:var(--ink);font:inherit;font-size:15px;font-weight:600;cursor:pointer;white-space:nowrap}.xnav button[aria-expanded=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}.xbadge{display:inline-grid;place-items:center;min-width:20px;height:20px;padding:0 5px;margin-left:4px;border-radius:10px;background:var(--p);color:#fff;font-size:12px}.xbadge[hidden]{display:none}.xq{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:0 max(3vw,14px) 10px}.xarea{padding:0 max(3vw,14px)}.xarea>details.rt{padding:0 0 12px}.xarea>details.rt[hidden],.xpanel[hidden]{display:none}.xpanel{display:flex;flex-wrap:wrap;gap:10px 22px;padding:12px 14px;margin-bottom:12px;border:1px solid var(--line);border-radius:14px;background:var(--card)}.xg{display:flex;flex-direction:column;gap:6px;min-width:0}.xgt{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--mute)}.xgb{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.xgh{flex-basis:100%;margin:0;font-size:13px;color:var(--mute)}.xin>.xopp{position:static;box-shadow:none;width:auto;max-height:none;border:0;padding:0;background:none}.xarea .xalb{margin-top:0}#xarea details.rt>.rtf{margin-top:0}.xvf{display:flex;flex-direction:column;gap:2px;margin-top:4px}.xvf i{font-style:normal}.xsA{color:#1a7f37;font-weight:700}.xsC{color:#9a6700}.xsO{color:#cf222e}.xoc{font-size:12px;margin:0 0 8px}.xoc table{border-collapse:separate;border-spacing:2px;margin:3px 0;width:100%}.xoc th{font-weight:600;font-size:10px;color:var(--mute);text-align:center}.xoc tr th:first-child{text-align:left;white-space:nowrap}.xoc td{text-align:center;color:#fff;font-size:10px;font-weight:700;border-radius:3px;padding:2px 0}.xoc td.xna{background:var(--line);color:var(--mute)}.xoc td.xnow{outline:2px solid var(--ink)}.xlgb{width:100%;min-height:40px;margin:0 0 8px;font:inherit;font-size:14px;font-weight:600;border:1.5px solid var(--p);border-radius:8px;background:var(--bg);color:var(--ink);cursor:pointer}.xlg{display:flex;flex-direction:column;gap:5px;margin:0 0 8px;padding:8px;border:1px solid var(--line);border-radius:10px;background:var(--card);font-size:13px}.xlg[hidden]{display:none}.xlg label{display:flex;justify-content:space-between;align-items:center;gap:6px}.xlg input,.xlg select{min-height:34px;font:inherit;font-size:14px;max-width:60%}.xlg small{color:var(--mute)}.xlg .go{min-height:40px;border:0;border-radius:8px;background:var(--p);color:#fff;font:inherit;font-weight:700;cursor:pointer}.xlgu{list-style:none;margin:0;padding:0}.xlgu li{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 10px;padding:6px 0;border-bottom:1px solid var(--line)}.xlgu button{all:unset;cursor:pointer;margin-left:8px;color:var(--mute)}.xlgh{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.xlgh input{min-height:40px;font:inherit;font-size:15px}.xlgh input[type=number]{width:6.5em}.xlgil{display:inline-flex;align-items:center;cursor:pointer}.xalb .go{min-height:44px;padding:0 18px;font:inherit;font-weight:700;border:0;border-radius:10px;background:var(--p);color:#fff;cursor:pointer}.xalb .cl{min-height:44px;padding:0 14px;font:inherit;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.xmcbt{min-height:44px;padding:0 14px;border:0;border-radius:22px;background:var(--p);color:#fff;font:inherit;font-weight:700;cursor:pointer;margin-left:auto}#xmc{position:fixed;inset:0;z-index:5000;background:#0b0d12;color:#fff;overflow-y:auto;padding:14px;font-size:20px}#xmc[hidden]{display:none}.xmcon{overflow:hidden}.xmch{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.xmch b{font-size:26px}.xmch span{color:#9aa4b2;font-size:15px;flex:1}.xmch button{width:56px;height:56px;border-radius:50%;border:2px solid #9aa4b2;background:none;color:#fff;font-size:26px;cursor:pointer}.xmcc{margin:14px 0;padding:14px;border-radius:16px;background:#151b24}.xmcn{display:flex;justify-content:space-between;gap:10px;align-items:baseline;font-size:24px;font-weight:700}.xmcn span{overflow:hidden;text-overflow:ellipsis}.xmcn b{font-size:34px;color:#58a6ff;white-space:nowrap}.xmcn small{font-size:16px;color:#9aa4b2}.xmci{color:#c9d1d9;font-size:17px;margin:6px 0}.xmcv{font-size:18px;min-height:1.2em}.xok{color:#3fb950}.xko{color:#f85149}.xmcg{display:block;margin-top:10px;padding:16px;border-radius:12px;background:#1f6feb;color:#fff;text-align:center;font-size:24px;font-weight:800;text-decoration:none}.xmcm{color:#9aa4b2;font-size:16px}.xfav[hidden]{display:none}.xcfp .xopp{width:min(340px,92vw)}.xcfp label{display:flex;align-items:center;justify-content:space-between;gap:6px;font-size:14px}.xcfp input{width:5.5em;min-height:36px}.xcfp small{color:var(--mute)}#xll{display:flex;flex-direction:column;gap:4px}#xlr{min-height:36px;font:inherit;font-size:14px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--ink);cursor:pointer}
.xcasa .xmais{color:#cf222e}.xcasa .xmenos{color:#1a7f37}.xav{margin:0 0 8px;padding:6px 8px;border-radius:8px;background:#fff4d6;color:#5c3d00;font-size:12px;font-weight:600}.xwr{margin-right:4px}.xrs2{margin-top:6px}.xalt{display:block;opacity:.8}.xld{display:block;color:var(--mute);font-size:12.5px;margin:2px 0 6px}.xldv{color:#b3261e;font-weight:600}
.xrc{max-width:640px;margin-top:10px;border:1px solid var(--line);border-radius:16px;overflow:hidden;font-size:15px}.xrc p{margin:0}.xrct{padding:14px 16px;display:flex;flex-wrap:wrap;gap:6px 22px}.xrct span{display:flex;flex-direction:column;color:var(--mute);font-size:13px}.xrct b{color:var(--ink);font-size:20px;font-variant-numeric:tabular-nums}
.xrcp{display:grid;grid-template-columns:28px 1fr auto;gap:4px 10px;align-items:center;padding:12px 16px;border-top:1px solid var(--line)}.xrcp .xrln{width:26px;height:26px;font-size:14px;margin:0}.xrcp button{all:unset;cursor:pointer;font-weight:700;text-decoration:underline dotted;min-width:0;overflow-wrap:anywhere}.xrcp button:focus-visible{outline:3px solid var(--casa);border-radius:6px}.xrcp div{min-width:0}.xrcp small{display:block;color:var(--mute);font-size:13.5px}.xrcp em{font-style:normal;font-weight:600;display:block;margin-top:2px}
.xrc a.xrn{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:0 16px;border-radius:12px;border:1px solid var(--line);color:var(--ink);text-decoration:none;font-weight:600}.xrc a.xrg{background:var(--bt);border-color:var(--bt);color:#fff;display:flex;margin:12px 16px 16px;min-height:48px;font-size:16px}.xrc+.xrd{max-width:640px;margin-top:4px}.xrlh{padding:12px 14px 6px;font-weight:700;font-size:14px}.xrlh small{font-weight:400;color:var(--mute)}.xrlp{background:color-mix(in srgb,var(--bt) 10%,transparent)}.xrln{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:50%;background:#0b57d0;color:#fff;font-size:12px;margin-right:6px}
.xalb{margin-top:10px;font-size:14px;max-width:900px}.xalb table{border-collapse:collapse;width:100%}.xalb td,.xalb th{padding:6px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}.xalb input[type=number]{width:5.5em;min-height:40px}.xalb input[type=checkbox]{width:20px;height:20px;accent-color:var(--p)}.xalb textarea{width:100%;font:12px monospace}.xalh{color:var(--mute);font-size:13px}.leaflet-popup-content{max-height:min(70vh,560px);overflow-y:auto;overscroll-behavior:contain}
/*des*/
:root{--r:14px;--sh:0 1px 2px rgb(0 0 0/.06),0 4px 14px rgb(0 0 0/.06);--pl:light-dark(#e8f0fe,#132038);--ok:light-dark(#1a7f37,#3fb950);--ko:light-dark(#cf222e,#f85149)}
:root[data-theme=dark]{--sh:0 1px 2px rgb(0 0 0/.4),0 6px 18px rgb(0 0 0/.35)}
body{-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
header{padding-top:14px;padding-bottom:8px;align-items:center}
header h1{letter-spacing:-.02em}
header button,header .xfav,header .xmcbt{min-height:40px;border-radius:20px}
/* menus: barra fixa no topo com separadores */
.xnav{position:sticky;top:0;z-index:1500;gap:6px;padding:8px max(3vw,14px);margin:0;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:saturate(1.4) blur(10px);-webkit-backdrop-filter:saturate(1.4) blur(10px);border-bottom:1px solid var(--line);scrollbar-width:none}
.xnav::-webkit-scrollbar{display:none}
.xnav button{min-height:42px;padding:0 14px;border:0;border-radius:21px;background:var(--card);font-size:14.5px;font-weight:600;color:var(--ink);transition:background .15s,color .15s}
.xnav button:hover{background:var(--pl)}
.xnav button[aria-expanded=true]{background:var(--p);color:#fff;border:0}
.xnav .xbadge{background:#fff;color:var(--p)}
.xq{padding-top:10px;gap:8px}
.xq select,.xq input[type=search]{border-radius:22px}
.xnav i{font-style:normal}
html:is([data-menu=xlgp],[data-menu=xcarp],[data-menu=xsyp]) .xq{display:none!important}html:is([data-menu=xlgp],[data-menu=xcarp],[data-menu=xsyp]) .xarea{margin-top:12px}
@media (min-width:901px){header{flex-wrap:nowrap!important}header>button{flex:none}header h1{white-space:nowrap}header .sub{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}#xlgcc{width:8em}}header .sub{flex:1 1 auto}header #tm{margin-left:0!important}header #xaa{margin-left:0!important}
/* números em destaque e gráfico */
.xkpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:0 0 12px}.xkpi>div{display:flex;flex-direction:column;gap:2px;padding:12px 14px;border:1px solid var(--line);border-radius:14px;background:var(--card);min-width:0}.xkpi span{font-size:13px;color:var(--mute)}.xkpi b{font-size:22px;line-height:1.2;letter-spacing:-.02em}.xkpi small{font-size:12.5px;color:var(--mute);line-height:1.35}
.xsm{display:none}.xsob{margin:0 0 10px}.xsob small{color:var(--mute)}
.xg1{background:light-dark(#257de0,#338ced)}.xg2{background:light-dark(#f47230,#e76624)}.xgr{border:1px solid var(--line);border-radius:14px;padding:12px 14px;margin-bottom:12px}.xalb p.xgl{display:flex;gap:16px;margin:0 0 6px;font-size:13px}.xgl i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px}
.xgrb{display:flex;align-items:stretch;gap:2px;height:176px;border:0}.xgrb button{all:unset;box-sizing:border-box;flex:1 1 0;min-width:0;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:2px;cursor:pointer;border-radius:8px;color:var(--mute)}.xgrb button:hover,.xgrb button:focus-visible{background:var(--card)}.xgrb button:focus-visible{outline:2px solid var(--p)}.xgrb button>i{width:min(24px,70%)}.xgrb button>em{font-style:normal;font-size:12px;font-weight:700;color:var(--ink);white-space:nowrap}.xgrb button>em+i{border-radius:4px 4px 0 0}.xgrb button>span{font-size:12px;line-height:22px;width:100%;text-align:center;border-top:1px solid var(--line);margin-top:-2px}.xalb p.xgt2{margin:6px 0 0;font-size:13.5px;min-height:1.4em;color:var(--ink)}
.xlf{display:flex;flex-wrap:wrap;gap:6px}.xlf button{min-height:38px;padding:0 13px;border:1px solid var(--line);border-radius:19px;background:var(--bg);color:var(--ink);font:inherit;font-size:14px;cursor:pointer}.xlf button[aria-pressed=true]{background:var(--p);border-color:var(--p);color:#fff}
/* separadores dentro de um menu */
.xsub{display:flex;gap:4px;overflow-x:auto;margin:0 0 14px;padding:4px;border-radius:14px;background:var(--card);scrollbar-width:none;scroll-margin-top:70px}.xsub::-webkit-scrollbar{display:none}
.xsub button{flex:1 0 auto;min-height:42px;padding:0 14px;border:0;border-radius:11px;background:none;color:var(--ink);font:inherit;font-size:14.5px;font-weight:600;white-space:nowrap;cursor:pointer}
.xsub button[aria-pressed=true]{background:var(--bg);box-shadow:var(--sh)}
.xalb{max-width:none}.xalb p,.xaj{max-width:900px}[data-s][hidden]{display:none!important}
.xarea :is(input[type=date],input[type=month],input[type=datetime-local],input[type=text],input:not([type])){border:1px solid var(--line,#d5d9e0);border-radius:10px;padding:0 8px;min-height:38px;background:var(--bg);color:var(--ink);font:inherit;box-sizing:border-box}.xopp label:has(>input[type=number]){display:grid!important;grid-template-columns:minmax(0,1fr) 6em 3.4em;gap:10px;align-items:center}.xopp label>input[type=number]{width:100%!important;box-sizing:border-box}.xfw{font-style:normal}.xsub i{font-style:normal}.xlgil{display:inline-flex!important;align-items:center;gap:6px}.xaj{margin:12px 0}.xarea details.xaj>summary{all:revert;cursor:pointer;color:var(--mute);font-size:14px;padding:8px 0}.xlge label.xlgil{padding:0 14px;min-height:38px}
#xlgl details.xrm>summary{background:none;color:var(--ink);border:0;border-radius:0;padding:4px 0;min-height:0;box-shadow:none;font-size:15px;font-weight:400;cursor:pointer;display:flex;flex-wrap:wrap;gap:2px 12px;justify-content:space-between;align-items:baseline;list-style:none}details.xrm>summary::-webkit-details-marker{display:none}details.xrm>summary::before{content:'▸';color:var(--mute);width:.8em}details.xrm[open]>summary::before{content:'▾'}details.xrm>summary .xrt{margin:0;flex:1}
/* painéis como cartões */
.xarea{padding-top:4px}
.xpanel,.xarea>details.xin>.xalb,.xarea>details.rt.xin>*:not(summary){border-radius:var(--r)}
.xpanel{border:1px solid var(--line);background:var(--bg);box-shadow:var(--sh);padding:16px 18px}
.xarea>details.xin{border:1px solid var(--line);border-radius:var(--r);background:var(--bg);box-shadow:var(--sh);padding:14px 16px;margin-bottom:12px}
.xgt{font-size:11.5px;letter-spacing:.06em}
.xalb>p,.xalb small{line-height:1.5}
.xalb h4,#xlgl h4{margin:20px 0 8px;font-size:12px;font-weight:800;text-transform:uppercase;letter-spacing:.07em;color:var(--mute)}
.xalb h4:first-child,#xlgl h4:first-child{margin-top:4px}
/* botões */
.go,.xalb .go,.xlg .go,.xlgs.go{min-height:44px;padding:0 18px;border:0;border-radius:12px;background:var(--p);color:#fff;font:inherit;font-weight:700;cursor:pointer;box-shadow:0 1px 2px rgb(31 111 235/.3)}
.go:hover{filter:brightness(1.07)}
.cl,.xalb .cl{min-height:44px;padding:0 14px;border:1.5px solid var(--bd);border-radius:12px;background:var(--bg);color:var(--ink);font:inherit;cursor:pointer}
.cl:hover{background:var(--card)}
input[type=number],select,input[type=search],input[type=text],input[type=month],input[type=datetime-local]{border-radius:10px}
input:focus,select:focus{border-color:var(--p);outline:none;box-shadow:0 0 0 3px color-mix(in srgb,var(--p) 25%,transparent)}
/* popup */
.leaflet-popup-content-wrapper{border-radius:16px;box-shadow:0 10px 30px rgb(0 0 0/.18)}
.leaflet-popup-content{margin:14px 16px}
.xc,.xlg,.xhs,.xoc{border-radius:12px}
.xlgb,.xfb,.xwat,.xshb{min-height:44px;border-radius:12px;font-weight:600}
.xlgb{background:var(--p);color:#fff;border-color:var(--p)}
/* cartões dos meses e resumo */
.xrm{background:var(--bg);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--sh);padding:14px 16px}
.xrm .xrt{font-size:18px;letter-spacing:-.01em;margin-bottom:8px}
.xrc{padding:8px 0 10px}
.xrc>b:first-child{display:inline-block;margin-bottom:2px}
.xrp{font-size:15px}
.xmenos{color:var(--ok)!important}.xmais{color:var(--ko)!important}
.xrtot{margin-top:8px;padding-top:8px;font-size:15px}
#xdtl .xdtc{width:8em}.xano{border-radius:var(--r);box-shadow:var(--sh)}
.xcons p{padding:8px 0;border-bottom:1px solid var(--line)}.xcons p:last-of-type{border-bottom:0}
/* tabelas */
.xtw{border:1px solid var(--line);border-radius:12px}
.xtw table{width:100%;border-collapse:collapse}
.xtw th{background:var(--card);text-align:left}
.xtw tbody tr:nth-child(even){background:color-mix(in srgb,var(--card) 55%,transparent)}
.xtw td,.xtw th{border-bottom:1px solid var(--line)}
.xtw tbody tr:last-child td{border-bottom:0}
/* lista de carregamentos */
.xlgm>summary{font-weight:600}
.xlgu li{align-items:center}
/* lista lateral e mapa */
.side li,#ls li{transition:background .12s}
.leaflet-control-zoom a,.xgeo{border-radius:10px!important}
.leaflet-bar{border-radius:12px!important;overflow:hidden;box-shadow:var(--sh)!important;border:0!important}
/* telemóvel */
@media (max-width:700px){
  header{gap:4px 10px;padding:12px 14px 6px}
  header h1{font-size:22px}
  .sub{font-size:13px}
  .xnav{position:static;display:grid;grid-template-columns:repeat(4,1fr);gap:6px;padding:8px 12px;overflow:visible}
  .xnav button{min-height:52px;padding:4px 2px;font-size:12px;border-radius:12px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;position:relative;white-space:nowrap}
  .xnav i{font-size:18px;line-height:1}.xnav .xbadge{position:absolute;top:4px;right:6px}
  .xlf{gap:5px;flex-wrap:nowrap}.xlf button{padding:0 9px;font-size:13.5px;white-space:nowrap;flex:1 1 auto}.xsd{display:none}.xsm{display:table-cell}.xkpi{grid-template-columns:1fr 1fr;gap:8px}.xkpi>div{padding:10px 12px}.xkpi b{font-size:20px}
  .xfw{display:none}#xnav button{font-size:11.5px!important;letter-spacing:-.01em}
  .xsub{position:sticky;top:0;z-index:20;scroll-margin-top:0}.xsub button{padding:0 6px;font-size:13.5px}.xsub i{display:none}
  .xhd{display:grid!important;grid-template-columns:1fr 1fr;gap:10px 12px;align-items:end}.xhd label{display:flex!important;flex-direction:column;align-items:stretch!important;gap:4px;font-size:13px;color:var(--mute);min-width:0}.xhd label.ck{flex-direction:row;align-items:center!important}.xhd input:not([type=checkbox]),.xhd select{flex:none!important;height:44px;width:100%!important;box-sizing:border-box;min-height:42px;font-size:16px;color:var(--ink)}
  #xmtl input{width:6em!important}#xlgl details.xrm>summary>span{flex:1 0 100%;padding-left:1.4em}
  #xdtl table,#xmtl table,#xdtl tbody,#xmtl tbody{display:block}#xdtl tr,#xmtl tr{display:flex;flex-wrap:wrap;align-items:center;gap:2px 8px;padding:8px;border-bottom:1px solid var(--line)}#xdtl td,#xmtl td{border:0;padding:2px 0}#xdtl td:first-child,#xmtl td:first-child{flex:1 0 100%;font-weight:600}
  .xq{padding:8px 12px 10px}
  .xq{display:grid;grid-template-columns:1fr 1fr auto;align-items:center}
  .xq .xsrch{grid-column:1/-1;max-width:none}
  .xq>*{width:100%;min-width:0}.xq>.xfav{width:auto}
  .xq label.rg{font-size:0;gap:0}.xq label.rg select{font-size:15px;width:100%}
  .xq input[type=search]{width:100%}
  header>button,header>.xfav{min-height:38px;padding:0 12px;font-size:14px}
  .xarea{padding:0 12px}
  .xpanel,.xarea>details.xin{padding:12px}
  #map{height:62vh;min-height:360px}
  .xrm{padding:12px}
  .xlgh{gap:6px}
}
/*xix: tema "mar e areia" do Xixaro*/
:root{--mar:light-dark(#063a52,#052a3d);--mar2:light-dark(#0c5f7f,#0a4159);--areia:light-dark(#f6f2ea,#061824);--bg:light-dark(#fff,#0b2334);--card:light-dark(#f8f5ef,#102e42);--ink:light-dark(#10262f,#e8f1f4);--mute:light-dark(#566a73,#9db3bd);--line:light-dark(#e7e1d6,#1b3f55);--bd:light-dark(#d5cdbf,#2a5570);--sea:light-dark(#cfe3ea,#04141f);--pl:light-dark(#e6f1f4,#12384e);--bt:light-dark(#0a587a,#3aa5cc);--btx:light-dark(#fff,#04202e);--cor:#f2643d;--casa:light-dark(#0c7a9e,#2f9fca);--fora:light-dark(#f2643d,#e8663f);--r:18px;--sh:0 1px 2px rgb(30 50 60/.05),0 8px 24px rgb(30 50 60/.07);--tit:"Outfit","Schibsted Grotesk",system-ui,sans-serif}
:root[data-theme=dark]{--sh:0 8px 24px rgb(0 0 0/.25)}
body{background:var(--areia);font-family:"Figtree","Schibsted Grotesk",system-ui,sans-serif}
h1,h2,h3,h4,.xkpi b,.pr,.xrm .xrt,.cnt strong,.xnbx>b:first-child,.pp h3,.xmch b{font-family:var(--tit)}
/* topo */
header{position:relative;background:var(--mar) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='1200' height='90' viewBox='0 0 1200 90'%3E%3Cg fill='none' stroke='%23fff' stroke-width='1.500'%3E%3Cpath opacity='.1' d='M0 30c150-40 300 40 600 0s450 40 600 0'/%3E%3Cpath opacity='.08' d='M0 48c150-40 300 40 600 0s450 40 600 0'/%3E%3Cpath opacity='.06' d='M0 66c150-40 300 40 600 0s450 40 600 0'/%3E%3C/g%3E%3C/svg%3E") center/1200px 90px repeat-x;color:#fff;padding-top:18px;padding-bottom:10px;gap:6px 12px}
header h1{font-weight:700;font-size:clamp(23px,2.6vw,31px);letter-spacing:-.02em;padding-left:62px;min-height:44px;display:flex;align-items:center;background:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 40'%3E%3Cpath d='M3 21C11 7 33 4 47 17L61 6q-5 13 0 28L47 24C33 37 11 35 3 21Z' fill='%23a9dbe8'/%3E%3Cpath d='M3 21C11 35 33 37 47 24l14 10q-3-7-3-13H3Z' fill='%23fff'/%3E%3Cpath d='m31 9-10 14h7l-3 10 12-15h-8Z' fill='%23f2643d'/%3E%3Ccircle cx='13' cy='17.500' r='2.600' fill='%23063a52'/%3E%3C/svg%3E") left center/52px auto no-repeat}
header .sub{color:#bcd9e2}
header>button,header .chip,header .xmcbt{border:1px solid rgb(255 255 255/.28)!important;background:rgb(255 255 255/.08)!important;color:#fff!important;font-weight:600;font-size:14.5px!important;box-shadow:none!important;padding:0 14px!important;opacity:1!important;text-decoration:none!important;display:inline-flex;align-items:center}
header>button:hover{background:rgb(255 255 255/.18)!important}header .xmcbt{background:var(--cor)!important;border-color:var(--cor)!important;color:#fff!important}
.xnav{background:var(--mar)!important;backdrop-filter:none;-webkit-backdrop-filter:none;border:0;padding-top:6px;padding-bottom:12px}
.xnav button{background:none;color:#d5e8ee;display:inline-flex;align-items:center;gap:8px;border-radius:12px;font-weight:600}
.xnav button:hover{background:rgb(255 255 255/.12);color:#fff}
.xnav button[aria-expanded=true]{background:#fff;color:#063a52}
.xnav i,.xsub i{display:inline-grid;place-items:center}.xnav i svg{width:20px;height:20px}.xsub i svg{width:18px;height:18px}.xnav svg,.xsub svg{fill:none;stroke:currentColor;stroke-width:1.900;stroke-linecap:round;stroke-linejoin:round}
.xnav .xbadge{background:var(--cor);color:#fff}
:focus-visible{outline-color:var(--casa)}.xnav :focus-visible,header :focus-visible{outline-color:#fff}
/* mapa e lista */
.xq{padding-top:14px}.xq select,.xq input[type=search],.xq .xfav{border:1px solid var(--line)!important;background-color:var(--bg);box-shadow:var(--sh);min-height:46px;border-radius:14px!important}
.wrap{border:0;gap:16px;padding:4px max(3vw,14px) 16px}
#map,.side{border-radius:var(--r);box-shadow:var(--sh);height:calc(100vh - 226px);min-height:460px}#map{overflow:hidden;isolation:isolate}
.side{border:1px solid var(--line);background:var(--bg)}
.cnt{align-items:center;padding:14px 16px}.cnt strong{font-size:22px;letter-spacing:-.02em}.views button{border-color:var(--line);border-radius:10px;font-weight:600}
li button[data-i]{padding:13px 16px;align-items:start}li button[data-i]:hover,li button[data-i]:focus-visible{background:var(--pl)}li i{margin-top:5px}
.nm{font-weight:600}.pr{font-size:18px;font-weight:700;letter-spacing:-.01em;line-height:1.25}
.nw{background:color-mix(in srgb,var(--cor) 16%,var(--bg));color:light-dark(#a8371a,#ffb39e);font-size:10.5px;padding:1px 7px;border-radius:8px}
.leaflet-container .leaflet-control-attribution{font-size:10.5px;line-height:1.5;background:color-mix(in srgb,var(--bg) 78%,transparent);color:var(--mute);border-radius:8px 0 0 0}.leaflet-control-attribution a{color:var(--mute)!important}.leaflet-popup-content{max-height:min(56vh,480px)}
.xhd button{white-space:nowrap;padding:0 8px!important}
.note{border:0;background:none}
/* cartões e botões */
.xpanel,.xarea>details.xin{border:0!important;padding:20px 22px!important}
.go,.xalb .go,.xlg .go,.xlgs.go,.rt .go,.xlge .go,#xsch label.go,#xrecb label.go,.xlgb,.xobd button.go{background:var(--bt)!important;color:var(--btx)!important;border-color:var(--bt)!important;box-shadow:none!important}
.cl,.xalb .cl,.rt .cl,.pt button,.chip,.pre button{border-width:1px!important;border-color:var(--bd)!important}
.pre button[aria-pressed=true],.xk .xkc[aria-pressed=true],.pt button[aria-pressed=true]{background:var(--bt)!important;border-color:var(--bt)!important;color:var(--btx)!important}
.pp .lk a{background:var(--bt);color:var(--btx);border-radius:12px}.leaflet-popup-content-wrapper{border-radius:18px}
input[type=number],select,input[type=search],.pt input,.xarea :is(input[type=date],input[type=month],input[type=datetime-local],input[type=text]){border:1px solid var(--bd)!important;background-color:var(--bg);color:var(--ink);border-radius:11px}
input[type=checkbox],input[type=range]{accent-color:var(--bt)!important}
input:focus,select:focus{border-color:var(--casa)!important;box-shadow:0 0 0 3px color-mix(in srgb,var(--casa) 22%,transparent)}
.rst a,.rk{color:var(--casa)}#xver{background:var(--mar)}
/* separadores, títulos, números */
.xsub{background:var(--card);border-radius:15px;margin-bottom:20px}.xsub button{color:var(--mute);display:inline-flex;align-items:center;justify-content:center;gap:8px}.xsub button[aria-pressed=true]{color:var(--ink);background:var(--bg)}
:root[data-theme=dark] .xsub button[aria-pressed=true]{background:#1b4a63}
.xalb h4,#xlgl h4,#xcarp h4{font-size:19px;font-weight:600;letter-spacing:-.01em;text-transform:none;color:var(--ink);margin:28px 0 12px}
.xgt{font-family:var(--tit);font-size:15px;text-transform:none;letter-spacing:0;color:var(--ink);font-weight:600}
.xkpi{gap:12px;margin-bottom:16px}.xkpi>div{border:0;border-radius:16px;padding:16px 18px;gap:4px;background:var(--card)}.xkpi b{font-size:28px;font-weight:600;font-variant-numeric:tabular-nums}.xkpi span{font-size:14px}
.xkpi>div:first-child{background:linear-gradient(140deg,var(--mar2),var(--mar));color:#fff}.xkpi>div:first-child :is(span,small){color:#c4dfe7}.xkpi>div:first-child b{color:#fff!important}
.xano{background:var(--pl);border:0;box-shadow:none;padding:14px 18px;border-radius:16px}
.xg1{background:var(--casa)}.xg2{background:var(--fora)}.xgr{border:0;background:var(--card);border-radius:16px;padding:16px 18px}.xgrb{height:190px}.xgrb button:hover,.xgrb button:focus-visible{background:var(--bg)}.xgrb button>i{width:min(24px,72%)}
.xlf button{border-color:var(--bd);font-weight:600}.xlf button[aria-pressed=true]{background:var(--bt);border-color:var(--bt);color:var(--btx)}
.xnbx{border:0;background:var(--card);border-radius:16px;padding:16px 18px}.xnbx>b:first-child{display:block;font-size:17px;font-weight:600;margin-bottom:8px}.xnbx .xtw{background:var(--bg)}#xmff{background:none;padding:0!important}
.xrec li{display:flex;gap:10px;align-items:flex-start;padding:12px 0;border-bottom:1px solid var(--bd)}.xrec li>div{flex:1;min-width:0}.xrec li small{display:block}.xrec li>span{text-align:right;white-space:nowrap}.xrec select{margin-top:6px;max-width:100%}.xrec .ck{min-height:44px;min-width:32px}
.xtw{border-radius:14px}.xtw td{padding-top:9px;padding-bottom:9px;font-variant-numeric:tabular-nums}.xtw th{color:var(--mute);font-weight:600}.xtw tbody tr:nth-child(even){background:none}
.xrm{box-shadow:none;border-radius:16px;padding:14px 18px}
.xlgu li{padding-top:11px!important;padding-bottom:11px!important}
.mudb h4{font-size:19px;font-weight:600;margin:22px 0 8px}
@media (min-width:701px){.xalb p.xhd{display:grid;grid-template-columns:repeat(auto-fit,minmax(116px,1fr));gap:12px;align-items:end;max-width:none;margin:0 0 18px}.xhd label{display:flex;flex-direction:column;gap:5px;font-size:14px;color:var(--mute);min-width:0}.xhd label:has(>input[type=datetime-local]){grid-column:span 2}.xhd label.ck{flex-direction:row;align-items:center}.xhd input:not([type=checkbox]),.xhd select{width:100%!important;height:44px;min-height:44px!important;font-size:15.5px;color:var(--ink);box-sizing:border-box}}
@media (max-width:900px){.wrap{gap:12px}#map{height:62vh}.side{height:auto}}
@media (max-width:700px){
  header{padding:14px 14px 8px;gap:8px;background-size:900px 68px}header h1{font-size:22px;padding-left:52px;background-size:44px auto;min-height:36px;flex:1 0 100%}header .sub{display:none}
  header>button{flex:1 1 auto;justify-content:center;min-height:40px}header #xaa{flex:0 0 auto}
  .xnav{padding:4px 10px 12px;gap:4px}.xnav button{display:flex;gap:4px;min-height:56px}.xnav i svg{width:22px;height:22px}
  .xpanel,.xarea>details.xin{padding:14px!important}.xsub i{display:none}.wrap{padding:0 12px 12px}
  .xkpi b{font-size:23px}.xkpi>div{padding:13px 14px}.xkpi{gap:8px}.xalb h4,#xlgl h4,#xcarp h4{font-size:18px;margin-top:24px}.xnbx{padding:14px}.xrm{padding:12px 14px}.xgr{padding:14px 10px}.xtw td,.xtw th{padding-left:4px;padding-right:4px;font-size:12.8px;letter-spacing:-.02em}.xtw th{font-size:12px}
  .leaflet-popup-content{max-height:max(150px,min(44vh,calc(var(--mh,100vh) - 72px)))}.leaflet-container:has(.leaflet-popup) :is(.xleg,.leaflet-control-zoom,.leaflet-control-layers,.xgeo,.leaflet-control-scale){display:none}
}
/* organização: 5 menus, páginas próprias */
header{position:sticky;top:0;z-index:1500;flex-wrap:nowrap;padding-top:10px;padding-bottom:10px;gap:14px}
header h1{white-space:nowrap}
.xnav{position:static;margin:0 0 0 auto;padding:0!important;gap:4px;background:none!important;overflow:visible}
header .xnav button{min-height:44px;background:none!important;border:0!important;color:#d5e8ee!important;padding:0 14px!important;font-size:15px!important}
header .xnav button:hover{background:rgb(255 255 255/.12)!important}
header .xnav button[aria-expanded=true]{background:#fff!important;color:#063a52!important}
.xmcbt svg{width:19px;height:19px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;margin-right:7px}
html[data-view=pag] .wrap{height:0;overflow:hidden;visibility:hidden;padding-top:0;padding-bottom:0}
html:not([data-view=mapa]) :is(.xq,.note,.xnote){display:none!important}
html:not([data-view=mapa]) .xarea{margin-top:18px}
html[data-view=pag] .xarea{max-width:1160px;margin-inline:auto;padding-bottom:24px}
#xn2{max-width:none;margin-bottom:14px;background:color-mix(in srgb,var(--ink) 7%,transparent)}#xn2[hidden]{display:none}#xn2 button[aria-expanded=true]{background:var(--bg);color:var(--ink);box-shadow:var(--sh)}
.xfb1{display:inline-flex;align-items:center;gap:8px;min-height:46px;padding:0 16px;border:1px solid var(--line);border-radius:14px;background:var(--bg);color:var(--ink);font:inherit;font-weight:600;font-size:15px;cursor:pointer;box-shadow:var(--sh)}.xfb1 svg{width:19px;height:19px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round}.xfb1[aria-expanded=true]{background:var(--bt);color:var(--btx);border-color:var(--bt)}.xfb1 .xbadge{background:var(--cor);color:#fff;margin:0}
#map,.side{height:calc(100vh - 166px)}
.cnt{flex-wrap:wrap}.cnt .sub{flex:1 0 100%;font-size:13px;color:var(--mute);order:3}
.xnote{margin:0;padding:0 max(3vw,14px) 20px}.xnote>summary{cursor:pointer;color:var(--mute);font-size:14px;padding:8px 0}.xnote .note{padding:0;max-width:1000px}
.xarea details.xnovo{margin:0 0 18px;background:var(--card);border-radius:16px;padding:0 18px}.xarea details.xnovo>summary{all:unset;display:flex;align-items:center;gap:10px;min-height:52px;font-weight:600;cursor:pointer;width:100%;color:var(--bt)}.xarea details.xnovo>summary::before{content:'+';display:grid;place-items:center;width:26px;height:26px;border-radius:50%;background:var(--bt);color:var(--btx);font-size:19px;line-height:1}.xarea details.xnovo[open]>summary::before{content:'–'}.xarea details.xnovo>summary:focus-visible{outline:3px solid var(--casa);border-radius:12px}.xarea details.xnovo[open]{padding-bottom:4px}
.rtf .xrmo{flex:1 0 100%}.rtf .xrmo>summary{all:unset;cursor:pointer;color:var(--bt);font-weight:600;font-size:15px;padding:8px 0;display:inline-block}.rtf .xrmo>summary::before{content:'+ '}.rtf .xrmo[open]>summary::before{content:'– '}.rtf .xrmo>summary:focus-visible{outline:3px solid var(--casa)}
#xasp button{min-height:44px;opacity:1!important;text-decoration:none!important;margin:0 8px 0 0!important}#xasp #xaa[aria-pressed=true]{background:var(--bt);color:var(--btx)}
@media (min-width:860px){#xp-c:not([hidden]){display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:24px 40px;align-items:start;align-content:start}#xp-c>.xg:nth-of-type(2){grid-column:2;grid-row:1/span 3}#xp-c>*:not(:nth-of-type(2)){grid-column:1}#xp-c>.xgh{grid-column:1}}
#xaql p.xhd,.xcp{margin-bottom:12px!important}
@media (max-width:1020px) and (min-width:701px){header .xnav button{padding:0 9px!important;gap:5px;font-size:14px!important}header .xnav i{display:none}header h1{font-size:21px}.xmcbt span{display:none}.xmcbt svg{margin:0}}
@media (max-width:700px){
  body{padding-bottom:calc(66px + env(safe-area-inset-bottom,0px))}
  header{padding:8px 14px;gap:8px}header h1{flex:1 1 auto;font-size:20px;min-height:42px;padding-left:50px}
  header>.xmcbt{flex:none;width:44px;min-height:44px;padding:0!important;justify-content:center}.xmcbt span{display:none}.xmcbt svg{margin:0;width:22px;height:22px}
  header .xnav{position:fixed;top:auto;left:0;right:0;bottom:0;display:grid;grid-template-columns:1fr 1fr 1.35fr 1fr 1fr;gap:0;padding:5px 6px calc(5px + env(safe-area-inset-bottom,0px))!important;background:var(--bg)!important;border-top:1px solid var(--line);box-shadow:0 -4px 18px rgb(20 40 50/.08)}
  header .xnav button{display:flex;flex-direction:column;gap:3px;min-height:54px;padding:4px 0!important;font-size:11.5px!important;color:var(--mute)!important;border-radius:12px}
  header .xnav button[aria-expanded=true]{background:var(--pl)!important;color:var(--bt)!important}
  header .xnav button:focus-visible{outline-color:var(--casa)}
  .xq{grid-template-columns:auto 1fr auto;padding-top:12px}.xq .xsrch{grid-column:1/-1}.xfb1{padding:0 13px}
  #map{height:calc(100dvh - 318px);min-height:320px}.side{height:auto}
  html:not([data-view=mapa]) .xarea{margin-top:12px}#xn2 i{display:none}
  .xsub{top:64px}#xn2{position:static}#xver{bottom:calc(78px + env(safe-area-inset-bottom,0px))}
  .xarea details.xnovo{padding:0 14px}
}

/* perto de ti, legenda e filtros ligados */
.xpt{margin:10px max(3vw,14px) 0;padding:12px 16px;border-radius:16px;background:var(--bg);box-shadow:var(--sh)}.xpt[hidden]{display:none}html:not([data-view=mapa]) .xpt,html[data-menu=f] .xpt{display:none}
.xpt p{margin:0 0 8px;font-weight:600;font-size:15px}.xpt p small{font-weight:400;color:var(--mute);margin-left:4px}.xpt .xptn{font-weight:400;margin:0}
.xptg{all:unset;cursor:pointer;color:var(--bt);font-weight:600;font-size:15px;min-height:28px;display:block}.xpt:has(>.xptg){padding:10px 16px}.xptl{all:unset;cursor:pointer;color:var(--bt);font-weight:600;font-size:14px;margin-left:8px}
.xptr{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}.xptr button{all:unset;box-sizing:border-box;display:flex;align-items:center;gap:10px;min-width:0;padding:9px 12px;border-radius:12px;background:var(--card);cursor:pointer}.xptr button:hover{background:var(--pl)}.xpt button:focus-visible{outline:3px solid var(--casa)}
.xptr i{flex:none;width:11px;height:11px;border-radius:50%}.xptr span{flex:1;min-width:0;display:flex;flex-direction:column}.xptr b{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:15px}.xptr small{color:var(--mute);font-size:13px}.xptr em{font:600 18px var(--tit);white-space:nowrap}
.xleg{padding:6px 10px;border-radius:10px;background:var(--bg);color:var(--ink);font:13px/1.3 inherit;font-family:inherit;box-shadow:var(--sh);white-space:nowrap}.xleg span{margin-left:8px}.xleg i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:4px}
.xlfp{flex:1 0 100%;order:4;display:flex;justify-content:space-between;align-items:center;gap:10px;margin:4px 0 0;padding:8px 12px;border-radius:10px;background:var(--pl);font-size:14px}.xlfp[hidden]{display:none}.xlfp button{all:unset;cursor:pointer;color:var(--bt);font-weight:700;white-space:nowrap;min-height:28px;display:flex;align-items:center}.xlfp button:focus-visible{outline:3px solid var(--casa)}
.chip[data-c]:is([data-c=p],[data-c=a],[data-c=g]) i{background:#0c7a9e!important}.chip[data-c=c] i{background:linear-gradient(90deg,#eda320 50%,#c2372b 50%)!important}
@media (min-width:901px){html[data-view=mapa] :is(#map,.side){height:calc(100vh - 268px);min-height:420px}html[data-view=mapa]:has(.xptg) :is(#map,.side){height:calc(100vh - 224px)}}
@media (max-width:700px){.xpt{padding:10px 12px}.xptr{grid-template-columns:1fr;gap:4px}.xptr button{padding:6px 10px}.xptr b{font-size:14.5px}.xptr em{font-size:16px}.xleg{font-size:11.5px;padding:5px 8px}.xleg span{margin-left:5px}}
#oc-q{flex:none!important;min-height:44px}
/* só o essencial à vista: secções que abrem ao tocar */
.xarea details.xsec,.xp details.xsec{margin:0;padding:0;border:0;border-top:1px solid var(--line);background:none;border-radius:0}
.xarea details.xsec>summary,.xp details.xsec>summary{all:unset;box-sizing:border-box;display:flex;align-items:center;gap:12px;width:100%;min-height:54px;padding:8px 2px;cursor:pointer;font-size:16px;font-weight:600;color:var(--ink)}
details.xsec>summary>span{flex:0 1 auto}details.xsec>summary>em{flex:1 1 0;min-width:0;text-align:right;font-style:normal;font-weight:500;font-size:14.5px;color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
details.xsec>summary::after{content:"";flex:none;width:8px;height:8px;margin:0 6px 0 0;border:solid var(--mute);border-width:0 2px 2px 0;transform:rotate(-45deg);transition:transform .15s}details.xsec[open]>summary::after{transform:rotate(45deg)}
.xarea details.xsec>summary:focus-visible,.xp details.xsec>summary:focus-visible{outline:3px solid var(--casa);border-radius:8px}
.xsb{padding:2px 2px 18px}.xsb>:first-child{margin-top:0}.xsb .xaj:first-child{margin-top:0}
.xvzf{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin:0 0 14px;max-width:560px}.xvzf label{display:flex;flex-direction:column;gap:5px;font-size:14px;color:var(--mute)}.xvzf input{width:100%;box-sizing:border-box;min-height:40px;border:1px solid var(--line);border-radius:10px;padding:0 10px;background:var(--bg);color:var(--ink);font:inherit}.xaj .xvzf{margin-top:12px}
.xval{list-style:none;margin:0 0 12px!important;padding:0!important}.xval li{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:11px 0;border-bottom:1px solid var(--line)}.xval li:last-child{border-bottom:0}.xval small{color:var(--mute)}.xval li>b{white-space:nowrap}
.xmtl li{padding:14px 0}.xmtl li>span{display:flex;flex-direction:column;gap:3px}.xmtl button{flex:none}
#xlgl .xlgu li{padding:0!important}#xlgl .xlgu li.xlge{padding:12px!important}
#xlgl .xrw{all:unset;box-sizing:border-box;display:flex;justify-content:space-between;gap:14px;width:100%;padding:11px 4px;cursor:pointer;margin:0}#xlgl .xrw>span{display:flex;flex-direction:column;gap:2px;min-width:0}#xlgl .xrw>span:last-child{text-align:right;flex:none}#xlgl .xrw small,.xlgm>summary small{color:var(--mute);font-size:13.5px;font-weight:400}#xlgl .xrw:hover{background:var(--card)}#xlgl .xrw:focus-visible{outline:3px solid var(--casa)}#xlgl .xrw b{overflow-wrap:anywhere}
.xarea .xlgm>summary{all:unset;box-sizing:border-box;list-style:none!important;display:flex!important;align-items:center;justify-content:space-between;gap:12px;width:100%;min-height:58px;padding:8px 2px;cursor:pointer;font-size:16px}.xlgm>summary>span{display:flex;flex-direction:column;gap:2px}.xarea .xlgm>summary:focus-visible{outline:3px solid var(--casa)}
#xp-f>.xsec,#xpf{flex:1 0 100%;grid-column:1/-1}#xfm .xsb{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:18px 28px}
.xrmg{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:10px}
.mudb .xsec ul{margin:0}
.xpg{margin:0 0 8px}.xpg b{display:block;font:600 27px/1.15 var(--tit);letter-spacing:-.02em}.xpg small{color:var(--mute);font-size:13.5px}
.xpa{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin:10px 0 12px}.pp .xpa>*{margin:0;width:auto;min-height:44px;display:flex;align-items:center;justify-content:center;text-align:center;box-sizing:border-box;padding:6px 4px;font-size:13.5px;line-height:1.2}.pp .xpa a{background:var(--bt);color:var(--btx);border-radius:12px;text-decoration:none;font-weight:600}.pp .xpa .xlgb{background:var(--card)!important;color:var(--ink)!important;border:1px solid var(--bd)!important}#map{scroll-margin-top:70px}#xp-c>.xsec{flex:1 0 100%}
.xp details.xsec>summary{min-height:46px;font-size:14.5px}.xp details.xsec>summary>em{font-size:13.5px}.pp .xsb table{margin-bottom:10px}
/* ficha do posto: preço em grande com a cor do mapa, estado ao lado, dois botões */
.xph{display:flex;align-items:flex-start;gap:10px;margin:0 0 10px;padding-right:14px}.xph>div{flex:1;min-width:0}.xph h3{overflow-wrap:anywhere}.xph .ad{margin:0;font-size:13px}.pp .xph .xfb{all:unset;flex:none;box-sizing:border-box;width:44px;height:44px;margin:-6px -6px 0 0;display:grid;place-items:center;font-size:25px;line-height:1;cursor:pointer;color:var(--mute);border-radius:12px}.pp .xph .xfb[aria-pressed=true]{color:#e09400}.pp .xph .xfb:focus-visible{outline:3px solid var(--casa)}
.xlvr{min-height:36px;padding:0 12px;font:inherit;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.xpg{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.xpg b{padding:6px 12px 7px;border-radius:12px;background:var(--pc);color:var(--pt)}.xpg>small{flex:1 0 100%}.xpg strong{color:var(--ink)}.xsec.xev{border-left:4px solid var(--bt)!important;padding-left:10px!important}.xevn{margin:0!important}.pp .lv{margin:12px 0 4px}.xpmo{all:unset;box-sizing:border-box;position:sticky;bottom:0;display:block;width:100%;min-height:40px;line-height:40px;margin-top:-40px;text-align:center;font-size:14px;font-weight:600;color:var(--bt);background:linear-gradient(transparent,var(--bg) 45%);cursor:pointer}.xpmo[hidden]{display:none}.xpmo:focus-visible{outline:3px solid var(--casa)}
.xpe{display:inline-flex;flex-direction:column;padding-left:18px;position:relative;font-weight:600;font-size:15px;line-height:1.2}.xpe[hidden]{display:none}.xpe small{font-weight:400;font-size:12px!important}.xpe::before{content:"";position:absolute;left:3px;top:5px;width:9px;height:9px;border-radius:50%;background:#8b97a0}.xpe[data-e=A]::before{background:#22a06b}.xpe[data-e=C]::before{background:#eda320}.xpe[data-e=O]::before{background:#c2372b}
.xpa{grid-template-columns:1.25fr 1fr}.pp .xpa .xnv{display:grid;grid-template-columns:1.2fr 1fr;gap:1px;padding:0;border-radius:12px;overflow:hidden;align-items:stretch}.pp .xpa .xnv a{display:grid;place-items:center;border-radius:0;font-size:14px}
/* símbolo do operador */
.xol{display:grid;place-items:center;width:32px;height:32px;border-radius:10px;background:hsl(var(--h) 58% 36%);color:#fff;font:700 14px/1 var(--tit);letter-spacing:-.02em}.xop3{font-size:12px}.xopv{background:hsl(var(--h) 88% 38%)}.xph>.xol{flex:none;width:40px;height:40px;font-size:17px}.xph>.xol.xop3{font-size:14px}
.xolg.xolg.xolg{width:62px;height:36px;padding:4px 5px;box-sizing:border-box;border-radius:9px;background:#fff;border:1px solid var(--line)}.xolg img{display:block;width:100%;height:100%;object-fit:contain;min-width:0;min-height:0}.xph>.xolg.xolg.xolg{width:76px;height:44px}.xmcn .xolg.xolg.xolg{width:84px;height:48px}
.xopp2{position:relative;width:62px;height:36px;grid-row:1/3;margin-top:2px}.xopp2>.xol{width:62px;height:36px}li button[data-i] .mt>span:first-child{min-width:0}li button[data-i] .mt>span:last-child:not(:first-child){flex:none}.xopp2 i{position:absolute;right:-6px;bottom:-6px;width:12px;height:12px;margin:0!important;border:2px solid var(--bg);box-sizing:content-box}li button[data-i]{column-gap:14px;grid-template-columns:62px minmax(0,1fr) auto}
/* bolhas */
.xbol span{display:grid;place-items:center;width:100%;height:100%;border-radius:50%;box-shadow:0 2px 8px rgb(10 30 45/.35)}.xbol b{display:grid;place-items:center;width:calc(100% - 11px);height:calc(100% - 11px);border-radius:50%;background:var(--bg);color:var(--ink);font:700 13.5px/1 var(--tit)}.xbol:hover span{filter:brightness(1.08)}.xbol:focus-visible{outline:3px solid var(--casa);border-radius:50%}
/* mapa escuro: só o OpenStreetMap continua invertido */
:root[data-theme=dark] .xvf .xsA{color:#5fd39a}:root[data-theme=dark] .leaflet-tile-pane{filter:none}:root[data-theme=dark] .leaflet-tile-pane .xinv{filter:invert(.92) hue-rotate(180deg) brightness(.88) saturate(.8)}
/* rota: Google Maps e Waze, e aviso do Plano B */
.xrnv{display:flex;flex-direction:column;gap:6px}.xrc .xrg+.xrwz{display:flex;margin:-6px 16px 16px;min-height:44px}.xrc .xrwn{padding:0 16px 14px;color:var(--mute);font-size:13px}
.xpb{max-width:640px;box-sizing:border-box;margin:10px 0;padding:14px 16px;border-radius:16px;border:2px solid #eda320;background:var(--bg);font-size:15px}.xpb p{margin:0 0 10px}.xpb small{display:block;color:var(--mute);font-size:13.5px}.xpb div{display:flex;gap:8px}.xpb button{flex:1;min-height:46px;border-radius:12px;border:1px solid var(--bd);background:var(--bg);color:var(--ink);font:inherit;font-weight:600;cursor:pointer}.xpb .xpbt{background:var(--bt);color:var(--btx);border-color:var(--bt)}
/* telemóvel: mapa inteiro, lista e filtros num painel que sobe */
.xpn,.xfv{display:none}
@media (max-width:700px){
  html[data-view=mapa] body{display:flex;flex-direction:column;height:100dvh;overflow:hidden;box-sizing:border-box}
  html[data-view=mapa] body>header,html[data-view=mapa] body>.xq{flex:none}
  html[data-view=mapa] .wrap{flex:1 1 0;min-height:0;display:block;padding:0 0 calc(var(--pk,80px) - 14px)}html[data-view=mapa] .wrap>div:first-child{height:100%}html[data-view=mapa] .leaflet-bottom{bottom:14px}
  html[data-view=mapa] #map{height:100%;min-height:0;border-radius:0;box-shadow:none}
  html[data-view=mapa]:not([data-menu=f]) .xarea{display:none}
  html[data-view=mapa] .side,html[data-menu=f] .xarea{position:fixed;left:0;right:0;bottom:calc(66px + env(safe-area-inset-bottom,0px));z-index:1400;margin:0;border:0;border-radius:20px 20px 0 0;background:var(--bg);box-shadow:0 -6px 24px rgb(10 30 45/.2);overflow-y:auto;overscroll-behavior:contain}
  html[data-view=mapa] .side{height:var(--pk,80px);min-height:0;transition:height .22s ease}
  html[data-painel=p] .side{overflow:hidden}html[data-painel=h][data-view=mapa] .side{height:56dvh}html[data-painel=f][data-view=mapa] .side{height:calc(100dvh - 140px)}
  html[data-menu=f] .side{display:none}html[data-menu=f] .xarea{max-height:calc(100dvh - 220px);padding:0}html[data-menu=f] .xarea .xpanel{border-radius:0;box-shadow:none;padding-bottom:0!important}
  html[data-view=mapa] .cnt{position:sticky;top:0;touch-action:none;cursor:grab;padding:0 16px 12px}
  html[data-view=mapa] .xpn{all:unset;display:grid;place-items:center;flex:1 0 100%;height:22px;cursor:pointer}.xpn i{width:44px;height:5px;border-radius:3px;background:var(--bd);margin:0}html[data-view=mapa] .xpn:focus-visible{outline:3px solid var(--casa)}
  .side .xpt{box-shadow:none;margin:8px 12px}.side .xnote{padding:0 16px 16px}
  .xfv{display:block;flex:1 0 100%;position:sticky;bottom:0;margin:0;padding:10px 0 14px;background:var(--bg)}.xfv button{width:100%;min-height:48px;border:0;border-radius:14px;background:var(--bt);color:var(--btx);font:inherit;font-weight:600;font-size:16px;cursor:pointer}
}
@media (prefers-reduced-motion:reduce){.side{transition:none!important}}
/* botão para mudar de mapa: desenho próprio (a imagem do Leaflet não vem com a página) */
.leaflet-control-layers{background:var(--bg)!important;color:var(--ink)!important;border-radius:12px!important}.leaflet-control-layers label{font-size:15px;line-height:1.3;padding:7px 4px;cursor:pointer}
.leaflet-container .leaflet-control-layers-toggle{background-image:none!important;display:grid;place-items:center;width:44px;height:44px}.leaflet-control-layers-expanded .leaflet-control-layers-toggle{display:none}
.leaflet-control-layers-toggle::before{content:"";width:24px;height:24px;background:var(--bt);-webkit-mask:var(--cam) center/contain no-repeat;mask:var(--cam) center/contain no-repeat;--cam:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23000' stroke-width='1.9' stroke-linejoin='round' stroke-linecap='round'%3E%3Cpath d='M12 3 3 8l9 5 9-5z'/%3E%3Cpath d='m3 12.500 9 5 9-5'/%3E%3Cpath d='m3 17 9 5 9-5'/%3E%3C/svg%3E")}
:root[data-theme=dark] .xgeo{color:var(--bt)}
/* modo carro com as cores do site */
#xmc{background:var(--areia,var(--bg));color:var(--ink);padding:0 14px 20px;box-sizing:border-box}:root[data-theme=dark] #xmc{background:#04121c}
.xmch{flex-wrap:nowrap;margin:0 -14px;padding:14px;background:#063a52;color:#fff}.xmch>div{flex:1;min-width:0}.xmch b{display:block;font-size:22px;line-height:1.2}.xmch span{display:block;color:#cfe3ea;font-size:15px;line-height:1.35;margin-top:2px}.xmch button{flex:none;width:52px;height:52px;border:0;background:rgb(255 255 255/.14);font-size:22px}
.xmcc{padding:16px;border-radius:18px;background:var(--bg);box-shadow:var(--sh)}.xmcn{justify-content:flex-start;align-items:center;gap:12px;font-size:20px}.xmcn>div{flex:1;min-width:0}.xmcn b{display:block;font:600 21px/1.2 var(--tit);color:var(--ink);white-space:normal;overflow-wrap:anywhere}.xmcn small{display:block;font-size:15.5px;font-weight:400;color:var(--mute);margin-top:3px}.xmcn .xol{flex:none;width:44px;height:44px;font-size:18px}.xmcn .xol.xop3{font-size:14px}
.xmci{display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;margin:14px 0;color:var(--ink)}.xmci>b{padding:7px 12px 8px;border-radius:12px;font:600 24px/1.1 var(--tit);white-space:nowrap}.xmci>b small{font-size:14px}.xmci .xpe{font-size:17px}.xmci .xpe::before{top:6px}.xmct{margin-left:auto;text-align:right}.xmct b{display:block;font:600 19px/1.2 var(--tit);white-space:nowrap}.xmct small{color:var(--mute);font-size:13px}
.xmcg{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:0;padding:0;background:none}.xmcg>*{all:unset;box-sizing:border-box;display:grid;place-items:center;min-height:58px;border-radius:14px;border:1px solid var(--bd);color:var(--ink);font-size:18px;font-weight:600;text-align:center;cursor:pointer}.xmcg>:first-child{background:var(--bt);border-color:var(--bt);color:var(--btx)}.xmcg>:focus-visible{outline:3px solid var(--casa)}.xmcm{color:var(--mute)}
/* preços no telemóvel: as linhas de «Em casa» ocupam o seu lugar */
@media (max-width:859px){#xp-c>.xg{flex:1 0 100%;min-width:0}#xp-c .xcf{flex-wrap:wrap;width:100%}#xp-c #xcar{flex:1 0 calc(100% - 40px);min-width:0}#xp-c :is(#xsa,#xsb){flex:1 1 90px}}
:root[data-theme=dark] .leaflet-control-scale-line{background:rgb(13 36 54/.85);border-color:#8fb0c0;color:#e6f0f4;text-shadow:none}
/* navegar aqui */
#xnvt,#xnvb,#xnva,#xnvc{display:none}
html[data-nav] body{overflow:hidden}html[data-nav] .wrap{visibility:visible!important}html[data-nav] .wrap>div:first-child{position:fixed!important;inset:0;height:100dvh!important;z-index:5100;background:var(--sea)}html[data-nav] #map{height:100%!important;min-height:0;border-radius:0!important}
html[data-nav] :is(.leaflet-overlay-pane,.xbol,.leaflet-control-container){display:none}
html[data-nav] #xnvt{position:absolute;z-index:1100;left:10px;right:10px;top:calc(10px + env(safe-area-inset-top,0px));max-width:560px;margin:0 auto;display:flex;align-items:center;gap:14px;padding:14px 16px;border-radius:20px;background:#063a52;color:#fff;box-shadow:0 6px 24px rgb(0 0 0/.35)}
#xnvs{flex:none;position:relative;width:58px;height:58px}#xnvs:empty{display:none}#xnvs svg{width:100%;height:100%;fill:none;stroke:#fff;stroke-width:5;stroke-linecap:round;stroke-linejoin:round}#xnvs i{position:absolute;left:0;right:0;top:20px;text-align:center;font:700 18px/20px var(--tit)}#xnvt>div{min-width:0}#xnvt b{display:block;font:600 32px/1.1 var(--tit)}#xnvx{display:block;font-size:18px;line-height:1.3;margin-top:3px;overflow-wrap:anywhere}
html[data-nav] #xnvb{position:absolute;z-index:1100;left:0;right:0;bottom:0;display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:14px 16px calc(14px + env(safe-area-inset-bottom,0px));background:var(--bg);color:var(--ink);border-radius:20px 20px 0 0;box-shadow:0 -6px 24px rgb(0 0 0/.25)}#xnvb>div{flex:1 0 100%;min-width:0}#xnvb>button{flex:1}#xnvb b{display:block;font:600 24px/1.2 var(--tit)}#xnvb span{display:block;color:var(--mute);font-size:15px;line-height:1.35}
#xnvb button,#xnvc{min-height:52px;padding:0 16px;border-radius:14px;border:1px solid var(--bd);background:var(--bg);color:var(--ink);font:inherit;font-size:16px;font-weight:600;cursor:pointer}#xnvb #xnvq{background:#b3261e;border-color:#b3261e;color:#fff}
html[data-nav] #xnvc:not([hidden]){display:block;position:absolute;z-index:1100;right:14px;bottom:170px;box-shadow:var(--sh)}html[data-nav] #xnva{display:block;position:absolute;z-index:1150;left:10px;right:10px;top:calc(130px + env(safe-area-inset-top,0px));max-width:560px;margin:0 auto}#xnva .xpb{box-shadow:0 6px 24px rgb(0 0 0/.35)}
.xnvp svg{width:48px;height:48px;transition:transform .3s}.xnvp circle{fill:#fff;fill-opacity:.95;stroke:#1d6ff2;stroke-width:3}.xnvp path{fill:#1d6ff2}
.xmcf{display:flex;flex-wrap:wrap;gap:10px;margin:14px 0 0}.xmcf>div{display:flex;flex:1 1 auto;border:1px solid var(--bd);border-radius:14px;overflow:hidden}.xmcf button{all:unset;box-sizing:border-box;flex:1 1 auto;min-height:48px;padding:0 12px;display:grid;place-items:center;font-size:16px;font-weight:600;color:var(--ink);white-space:nowrap;cursor:pointer}.xmcf button[aria-pressed=true]{background:var(--bt);color:var(--btx)}
#xmcl .xmcr{all:unset;box-sizing:border-box;margin-top:10px;width:100%;display:flex;align-items:center;gap:12px;padding:12px 14px;border-radius:16px;background:var(--bg);box-shadow:var(--sh);color:var(--ink);cursor:pointer}.xmcr .xol{flex:none;width:38px;height:38px}.xmcq{flex:1;min-width:0}.xmcq>b{display:block;font:600 17px/1.25 var(--tit);overflow-wrap:anywhere}.xmcq>small{display:block;font-size:14.5px;color:var(--mute);margin:2px 0 4px}.xmcr .xpe{font-size:14.5px}.xmcr .xmct{flex:none}.xmcr .xmct>b{display:inline-block;padding:4px 9px 5px;border-radius:10px;font-size:17px}.xmcr .xmct>b small{font-size:11px;color:inherit}.xmcr .xmct>small{display:block;margin-top:4px}
#xmcl .xmcv{all:unset;box-sizing:border-box;margin-top:12px;width:100%;min-height:54px;display:grid;place-items:center;border:1px solid var(--bd);border-radius:14px;font-size:17px;font-weight:600;color:var(--ink);cursor:pointer}#xmcl button:focus-visible{outline:3px solid var(--casa);outline-offset:-3px}
.xmcg>.xmna{grid-column:1/-1;background:var(--bt)!important;border-color:var(--bt)!important;color:var(--btx)!important}.xmcg>.xmna~*{background:none;border-color:var(--bd);color:var(--ink)}
.xrc button.xrna{all:unset;box-sizing:border-box;display:flex;align-items:center;justify-content:center;width:calc(100% - 32px);margin:14px 16px 0;min-height:52px;border-radius:12px;background:var(--bt);color:var(--btx);font-weight:600;font-size:17px;cursor:pointer}.xrc button.xrna:focus-visible{outline:3px solid var(--casa)}.xrna+a.xrg{background:none!important;color:var(--ink)!important;border-color:var(--line)!important}
.pp .lk button{flex:1;padding:9px 8px;border-radius:8px;border:1px solid var(--bd);background:var(--card);color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
@media (prefers-reduced-motion:reduce){.xnvp svg{transition:none}}
/* atualizar agora */
.xat{flex:1 0 100%!important}#xatd{margin:0 0 6px;max-width:560px}#xatd>div{display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid var(--line)}#xatd dt{color:var(--mute);font-size:15px}#xatd dd{margin:0;font-weight:600;font-size:15px;text-align:right}.xatv{margin:10px 0 0!important}.xatn{margin:0 0 18px;font-size:13.5px;color:var(--mute)}.xatb{display:grid;grid-template-columns:1fr 1fr;gap:10px;max-width:560px}.xatb button{all:unset;box-sizing:border-box;display:flex;flex-direction:column;gap:3px;padding:12px 14px;border-radius:14px;border:1px solid var(--bd);cursor:pointer}.xatb button:hover{background:var(--pl)}.xatb button:focus-visible{outline:3px solid var(--casa)}.xatb button:disabled{opacity:.55;cursor:default}.xatb b{font:600 17px/1.2 var(--tit);color:var(--bt)}.xatb small{color:var(--mute);font-size:13px;line-height:1.35}
#xatf{margin:12px 0 0}#xatf[hidden]{display:none}#xatf label{display:block;font-size:14px;margin-bottom:6px}#xatf span{display:flex;gap:8px;max-width:560px}#xatf input{flex:1;min-width:0;min-height:46px;padding:0 12px;border:1px solid var(--bd);border-radius:12px;background:var(--bg);color:var(--ink);font:inherit;font-size:16px}#xatf button,#xatm button{min-height:46px;padding:0 16px;border:0;border-radius:12px;background:var(--bt);color:var(--btx);font:inherit;font-weight:600;cursor:pointer}#xatm{margin:10px 0 0;font-size:15px}
@media (min-width:860px){#xp-c>.xat{grid-column:1/-1!important;grid-row:1!important}#xp-c:not([hidden])>.xg:nth-of-type(2){grid-column:1!important;grid-row:auto!important}#xp-c:not([hidden])>.xg:nth-of-type(3){grid-column:2!important;grid-row:2/span 3!important}}
</style>"""
X_JS = r"""/*xt*/
const X=(()=>{
const SK='ev-x1',CL={ac:'AC até 22 kW',dc:'DC rápido até 149 kW',hp:'DC ultra 150 kW+'};
const LD={ford:[15,10,9,6,8],kia:[15,12,12,6,8],out:[15,10,9,6,8]},LB=['até 3,7 kW (tomada)','AC até 11 kW','AC até 22 kW','DC até 50 kW','DC acima de 50 kW'];
const S={ops:null,kc:{ac:true,dc:true,hp:true},fav:[],fo:false,ord:'p',car:'',sa:20,sb:80,rts:[],hp:0.15,hk:7.4,loss:{},pm:'c',tv:10,al:{}};
try{const v=JSON.parse(localStorage.getItem(SK)||'{}');if(v&&typeof v==='object')Object.assign(S,v)}catch(e){}
if(!S.hpc||typeof S.hpc!=='object')S.hpc={};if(!S.hkc||typeof S.hkc!=='object')S.hkc={};
const hpOf=ck=>S.hpc[ck]!=null?S.hpc[ck]:S.hp,hkOf=ck=>S.hkc[ck]!=null?S.hkc[ck]:S.hk;
if(!S.kc||typeof S.kc!=='object')S.kc={ac:true,dc:true,hp:true};
['fav','rts'].forEach(k=>{if(!Array.isArray(S[k]))S[k]=[]});
['loss','al'].forEach(k=>{if(!S[k]||typeof S[k]!=='object')S[k]={}});
for(const k in LD)if(!Array.isArray(S.loss[k])||S.loss[k].length!==5)S.loss[k]=LD[k].slice();
const sv=()=>{S.fav=[...FAV];S.ops=OPS?[...OPS]:null;S.ts=Date.now();try{localStorage.setItem(SK,JSON.stringify(S))}catch(e){}syPush()};
const key=r=>r[0]+'|'+r[1]+'|'+r[2];
let FAV=new Set(S.fav),OPS=Array.isArray(S.ops)?new Set(S.ops):null,ME=null,H=null,H0='',HP=null,HD=new Set(),KM=new Map(),PR=null,fitNx=false,meL=null,GB=null;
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
  pc.sort((a,b)=>b-a).forEach(kw=>L_.push({f:kw>22?'DC':'AC',kw,p:epE(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1}));
  if(mx&&!pc.includes(mx))L_.unshift({f:mx>22?'DC':'AC',kw:mx,p:pc.length&&r[8]!=null?r[8]*d:epE(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1});
  if(!L_.length)L_.push({f:'AC',kw:0,p:epE(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1});
  if(mx>22&&!L_.some(c=>c.f==='AC'))L_.push({f:'AC',kw:22,p:r[8]!=null?r[8]*d:epE(r),fee:+r[9]||0,mn:+r[10]||0,n:1,ap:1,su:1});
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
const casa=(ck,a,b)=>{const {E,h}=carga(ck,false,hkOf(ck),a,b);return {kwh:E,h,tot:E*hpOf(ck)}};
function melhor(r){const V=XV[carK()];let best=null;
  conns(r).forEach((c,j)=>{if(!serve(c,V))return;const s=sim(c,V);if(s&&(!best||s.tot<best.s.tot-1e-9||(Math.abs(s.tot-best.s.tot)<1e-9&&s.h<best.s.h)))best={c,s,j}});return best}
// ---- o mais barato de todos os cartões (contas em outros_cartoes.py); enquanto esses dados não chegam, vale a Electroverse
const mbO=()=>window.EVOC&&EVOC.best?EVOC:null,mb=(r,ck)=>{const o=mbO();return o?o.best(r,ck):null},uso=r=>!!(r[14]||mb(r));
// conectores com a melhor opção de cada ficha; pe = €/kWh com tudo incluído, cd = cartão
function connsB(r,ck){const o=mbO(),L=conns(r);if(!o)return L;const B=o.porFicha(r,ck);return L.map((c,j)=>{const b=B[j];return b?{...c,...o.linha(r,b,ck),pe:b.pe,zero:b.zero,cd:b.n}:{...c,p:null}})}
const peC=c=>c.pe??c.p,cdT=c=>c&&c.cd?' com '+esc(c.cd):'';
function melhorT(r,ck){const o=mbO(),b=o&&o.best(r,ck);if(!o)return melhor(r);if(!b||!serve(b.c,XV[ck||carK()]))return null;return {c:{...conns(r)[b.j],pe:b.pe,cd:b.n},j:b.j,s:{kwh:b.E,h:b.h,tot:b.t,kw:b.E/b.h}}}
const cart=r=>{const b=mb(r);return b?'com '+esc(b.n)+(b.k&&b.k.q?' (confirma se aceita)':''):r[7]==null?'':'Electroverse'+(r[9]?' · + '+eur(r[9])+' ativ.':'')},semAt=r=>{const o=mbO(),b=mb(r);return b?!o.linha(r,b).fee:!r[9]};
// preço principal da ficha do posto
function cab(g,r,o,q){if(!o)return;const n=nivE(o.pe,o.zero);g.style.setProperty('--pc',COR[n]);g.style.setProperty('--pt',n==='m'?'#1d1500':'#fff');g.querySelector('b').textContent=eur(o.pe)+'/kWh';
  g.lastElementChild.innerHTML=`com <strong>${esc(o.n)}</strong>${o.k&&o.k.p?' ('+esc(o.k.p)+')':''} · ≈ ${eur(o.t)} de ${S.sa} a ${S.sb} %, tudo incluído${q?', '+esc(q):''}${o.ix&&o.ix.e?' · estimativa':''}${o.k&&o.k.q?' · confirma na app se aceita este posto':''}${o.k&&o.k.sub?' · + '+eur(o.k.sub)+'/mês':''}`}
let CT='',CC=[];
function custo(r,i){if(mbO())return melhorT(r);const t=carK()+'|'+S.sa+'|'+S.sb+'|'+st.sub.pd+st.sub.io;if(t!==CT){CT=t;CC=[]}if(i==null)return melhor(r);return CC[i]!==undefined?CC[i]:(CC[i]=melhor(r))}
// ---- filtros
const allK=()=>S.kc.ac&&S.kc.dc&&S.kc.hp;
const kwOk=r=>{if(allK())return true;const lim=st.mx<MXA?st.mx+1e-9:Infinity;const o=mbO(),B=o&&o.porFicha(r);return conns(r).some((c,j)=>{const k=cls(c),p=B?B[j]&&B[j].pe:c.p;return k&&S.kc[k]&&(lim===Infinity||(p!=null&&p<=lim))})};
const opOk=r=>!OPS||OPS.has(r[4]);
const favOk=r=>!S.fo||FAV.has(key(r));
const hav=(a,b,c,d)=>{const t=Math.PI/180,x=Math.sin((c-a)*t/2),y=Math.sin((d-b)*t/2);return 12742*Math.asin(Math.sqrt(x*x+Math.cos(a*t)*Math.cos(c*t)*y*y))};
const dist=r=>ME?hav(ME.lat,ME.lon,r[12],r[13]):null;
const cmp=(x,y)=>{if(S.ord==='d'&&ME)return dist(x[0])-dist(y[0]);if(S.ord==='c'){const a=custo(x[0],x[1]),b=custo(y[0],y[1]);return (a?a.s.tot:1e9)-(b?b.s.tot:1e9)}return 0};
const fk=v=>v<1?Math.round(v*1000)+' m':v.toLocaleString('pt-PT',{maximumFractionDigits:v<10?1:0})+' km';
const fmin=h=>{const m=Math.round(h*60);return m<60?m+' min':Math.floor(m/60)+' h '+String(m%60).padStart(2,'0')};
const li=(r,i)=>{const o=[];if(S.ord==='c'){const b=custo(r,i);o.push(b?'≈ '+eur(b.s.tot):'sem custo')}if(ME)o.push('📍 '+fk(dist(r)));if(RT.tk&&RT.si&&RT.si[i]&&RT.tk[i])o.unshift(tomN(RT.tk[i])+': '+eur(peC(RT.tk[i])));return o.length?'<small class="xli">'+o.join(' · ')+'</small>':''};
const star=r=>(FAV.has(key(r))?'<span class="xst" title="Favorito">★</span>':'')+(r[16]==='O'||(r[15]!=null&&anom(r))?'<span class="xwr" title="Fora de serviço ou preço fora do normal">⚠️</span>':'');
// ---- histórico de preço (historico.csv): degraus com o preço mais baixo de tabela
const pf=v=>v===''||v==null?null:parseFloat(String(v).replace(',','.'));
const csvl=l=>{const o=[];let c='',q=false;for(let i=0;i<l.length;i++){const ch=l[i];if(q){if(ch==='"'){if(l[i+1]==='"'){c+='"';i++}else q=false}else c+=ch}else if(ch==='"')q=true;else if(ch===';'){o.push(c);c=''}else c+=ch}o.push(c);return o};
const dd=d=>d.slice(8,10)+'/'+d.slice(5,7);
const tms=d=>Date.parse(d+'T12:00:00Z');
// precos.json tem as mudanças de todos os postos desde HP.d0; antes disso só há as do historico.csv (postos baratos)
const kpre=r=>r[12].toFixed(5)+'|'+r[13].toFixed(5)+'|'+[...r[0]].slice(0,25).join('');
function hev(r){const v=H&&H.get(key(r))||[],k=kpre(r);if(!HP||HD.has(k))return v;
  return v.filter(e=>e[0]<HP.d0).concat((HP.h[k]||[]).map(e=>[e[0],e[1]==null?'novo':'preco',e[1],e[2]]))}
function hist(r){
  if(!H)return '<div class="xhs">Histórico de preço: a carregar…</div>';
  const ev=hev(r),d0=HP&&!HD.has(kpre(r))?HP.d0:r[7]<0.36?H0:'';
  if(!ev.length||(ev.length===1&&ev[0][1]==='novo'))return d0&&r[7]!=null?`<div class="xhs">Sem mudanças de preço registadas desde ${dd(ev.length?ev[0][0]:d0)}</div>`:'';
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
  return `<div class="xhs"><b>Histórico do preço mais baixo na Electroverse</b> <small>(tabela, €/kWh)</small>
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
    const hk=Math.min(hkOf(carK()),XV[carK()].ac),lh=Math.round(lossP(carK(),false,hk)*100);
    h+=`<div class="xcd xcasa">🏠 Em casa (${eur(hpOf(carK()),3)}/kWh, tomada de ${String(hkOf(carK())).replace('.',',')} kW${hk<hkOf(carK())?', o carro só aceita '+String(hk).replace('.',',')+' kW':''}): ~${cs_.kwh.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh com ${lh} % de perdas, ~${fmin(cs_.h)} a carregar · ≈ ${eur(cs_.tot)} · <b class="${df>0.005?'xmais':'xmenos'}">${Math.abs(df)<0.005?'custa o mesmo':df>0?'aqui pagas mais '+eur(df):'aqui poupas '+eur(-df)}</b></div>`}
  if(cs[0]&&cs[0].ap)h+='<div class="xcd"><small>Fichas e preços por conector aparecem depois da próxima recolha diária; por agora a estimativa usa o preço mais baixo e a potência do posto.</small></div>';
  return h+'</div>';
}
function popF(html){const w=document.createElement('div');w.innerHTML=html;const p=w.querySelector('.pp'),x=w.querySelector('.xp');if(!p||!x)return w;const rr=p._r=PR;{const l=w.querySelector('.lv');if(l)l.dataset.done=1} // o estado ao vivo é pedido por aoVivo()
  const q=s=>w.querySelector(s),tb=p.querySelector(':scope>table'),lk=q('.lk'),lv=q('.lv'),xc=q('.xc'),T=(t,v,els)=>{els=els.filter(Boolean);if(!els.length)return null;const d=document.createElement('details');d.className='xsec';d.innerHTML=`<summary><span>${t}</span><em></em></summary><div class="xsb"></div>`;d.querySelector('em').textContent=v||'';d.lastChild.append(...els);x.append(d);return d};
  const val=t=>{const l=tb&&[...tb.rows].find(l=>l.cells[0].textContent.startsWith(t));return l?l.cells[1].firstChild.textContent.trim():''};
  const g=document.createElement('div');g.className='xpg';const at=val('Taxa'),mi=val('Por minuto');g.innerHTML='<b></b><small></small>';g.firstChild.textContent=val('Preço mais baixo');g.lastChild.textContent=[at&&at!=='nenhuma'?'+ '+at+' de ativação':'',mi&&mi!=='nada'?'+ '+mi:'',val('Operador')].filter(Boolean).join(' · ');
  {const e=parseFloat(g.firstChild.textContent.replace(',','.')),n=isNaN(e)?'s':e===0?'g':e<0.20?'b':e<0.45?'m':'c',r=rr;g.style.setProperty('--pc',COR[n]);g.style.setProperty('--pt',n==='m'||n==='s'?'#1d1500':'#fff');if(isNaN(e))g.firstChild.textContent='Sem preço';
    const t=q('.tag'),h=q('h3'),ad=q('.ad'),hd=document.createElement('div');if(t)t.remove();hd.className='xph';hd.innerHTML=opB(val('Operador'))+'<div></div>';h.before(hd);hd.lastChild.append(h,ad);if(r)g.firstChild.insertAdjacentHTML('afterend',estE(r))}
  const ac=document.createElement('div');ac.className='xpa';const fb=q('.xfb'),cb=q('.xlgb');if(lk){const nv=document.createElement('span'),a=lk.lastElementChild,m=/destination=([-\d.]+),([-\d.]+)/.exec(a.href);nv.className='xnv';nv.append(a);if(m)nv.insertAdjacentHTML('beforeend',wzA(m[1],m[2]));ac.append(nv)}if(cb){cb.textContent='Carreguei aqui';ac.append(cb)}if(fb){fb.textContent=fb.getAttribute('aria-pressed')==='true'?'★':'☆';fb.setAttribute('aria-label','Favorito');fb.title='Favorito';q('.xph').append(fb)}
  const cus=()=>{const c=x.querySelector('.xc input:checked');return c?c.closest('label').querySelector('b').textContent:''},oc=q('.oc:not(.ix)'),ix=q('.ix'),av=[...x.children].find(e=>e.classList.contains('xav')),rf=q('.xlg'),xd=q('.xd');
  const ld=q('.xld');x.prepend(...[g,ld&&ld.classList.contains('xldv')?ld:null,av,ac,rf,q('.fi')].filter(Boolean));
  if(rr&&mb(rr))mbO().cab(w,rr,mb(rr).j);
  const ne=document.createElement('p');ne.className='xevn';ne.textContent=rr&&!rr[14]?'Este posto não funciona com a Electroverse.':'Sem preço na Electroverse.';
  const dc=T('Electroverse',xc?cus():'sem preço',[xc||ne]);dc.classList.add('xev');dc.addEventListener('change',()=>setTimeout(()=>dc.querySelector('em').textContent=cus(),0));
  T('Outros cartões',oc?oc.dataset.r||'sem preço':'',[oc]);
  T('Indexados',ix?ix.dataset.r||'sem preço':'',[ix]);
  x.append(...[lv,ld&&!ld.classList.contains('xldv')?ld:null].filter(Boolean));
  {const xh=q('.xh'),r=rr,d=xh&&xh.firstChild&&T('Histórico na Electroverse',r?histR(r):'',[xh]);if(d){d.classList.add('xhd2');d.open=!!d.querySelector('svg')}}
  T('Horas mais livres','',[q('.xocw')]);
  if(lk&&rr){const b=document.createElement('button');b.type='button';b.textContent='Navegar aqui';b.dataset.navI=P.indexOf(rr);lk.prepend(b)}
  T('Todos os dados','',[xd,tb,q('.xwat'),q('.xshb'),lk]);
  const mais=document.createElement('button');mais.type='button';mais.className='xpmo';mais.hidden=true;mais.textContent='Ver mais ↓';w.append(mais);
  return w}
// volta a pôr a ficha aberta inteira dentro do mapa (a altura dela ou a do mapa mudou)
function fichaVe(){const p=map._popup;if(p&&p.isOpen())try{p.options.autoPanPaddingBottomRight=TEL.matches?[5,22]:null;p._updateLayout();p._updatePosition();p._adjustPan()}catch(_){}}
// a ficha é mais alta do que a janela: enquanto houver mais para ver, fica um botão no fundo
map.on('popupopen',e=>{const el=e.popup.getElement(),c=el&&el.querySelector('.leaflet-popup-content'),b=c&&c.querySelector('.xpmo'),p=c&&c.querySelector('.pp');if(!b||!p||c._mais)return;c._mais=1;
  const v=()=>{const b=c.querySelector('.xpmo');if(b)b.hidden=c.scrollHeight-c.scrollTop-c.clientHeight<24};
  c.addEventListener('scroll',v,{passive:true});c.addEventListener('click',e=>{if(e.target.closest('.xpmo'))c.scrollBy({top:c.clientHeight*.75,behavior:'smooth'})});
  if(window.ResizeObserver)new ResizeObserver(v).observe(p);v()});
document.addEventListener('toggle',e=>{const d=e.target;if(d.classList&&d.classList.contains('xsec')&&d.closest('.leaflet-popup'))fichaVe()},true);
// datas da última atualização: recolha completa (dia no cabeçalho; hora pelos postos caros), leitura rápida dos baratos e estado (ESD, hora de Portugal)
const PRD=(m=>m&&new Date(+m[3],m[2]-1,+m[1]))(/preços recolhidos a (\d\d)\/(\d\d)\/(\d{4})/.exec((document.querySelector('.sub')||document.body).textContent));
const dT=(d,h,c)=>{const n=Math.round((new Date().setHours(0,0,0,0)-new Date(d).setHours(0,0,0,0))/864e5),dd=x=>String(x).padStart(2,'0');return (n<=0?'hoje':n===1?'ontem':dd(d.getDate())+'/'+dd(d.getMonth()+1))+(h?(c?' ':' às ')+dd(d.getHours())+':'+dd(d.getMinutes()):'')};
function datas(){const ca=[];let mx=0;P.forEach(r=>{if(!r[18])return;if(r[18]>mx)mx=r[18];const q=(r[17]||[]).map(c=>c[2]).filter(v=>v!=null);if(q.length&&Math.min(...q)>0.2)ca.push(r[18])});
  ca.sort((a,b)=>a-b);const cp=ca.length>1000?ca[Math.floor(ca.length*.99)]:0,D=x=>new Date(x*6e4),m=/^(\d\d)\/(\d\d) (\d\d):(\d\d)$/.exec(ESD);let es=null;
  if(m){const a=new Date();es=new Date(a.getFullYear(),m[2]-1,+m[1],+m[3],+m[4]);if(es-a>864e5)es.setFullYear(a.getFullYear()-1)}
  return {todos:cp?D(cp):PRD,hora:!!cp,bar:mx&&mx>(cp||(PRD?PRD/6e4:0))+20?D(mx):null,est:es}}
function datasVe(){const d=datas(),sb=document.querySelector('.cnt .sub'),l=$('xatd'),b=d.bar||d.todos;
  if(sb)sb.textContent=[b&&`Preços${d.bar?' baratos':''} ${dT(b,d.bar||d.hora,1)}`,d.est&&`estado ${dT(d.est,1,1)}`].filter(Boolean).join(' · ');
  if(l)l.innerHTML=[['Preços até 0,20 €',d.bar||d.todos,d.bar||d.hora],['Todos os preços',d.todos,d.hora],['Estado dos postos',d.est,1]].filter(x=>x[1]).map(x=>`<div><dt>${x[0]}</dt><dd>${dT(x[1],x[2])}</dd></div>`).join('')}
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')datasVe()});
// quando o preço deste posto foi lido (índice 18); sem essa hora, vale o dia da recolha completa
function lidoTxt(r){const hm=d=>d.toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'}),dia=d=>Math.round((new Date().setHours(0,0,0,0)-new Date(d).setHours(0,0,0,0))/864e5),nd=n=>n<=0?'hoje':n===1?'ontem':`há ${n} dias`;let n,t='';
  if(r[18]){const d=new Date(r[18]*6e4);n=dia(d);t=nd(n)+' às '+hm(d)}
  else{if(!PRD)return '';n=dia(PRD);t=nd(n)}
  return `<small class="xld${n>2?' xldv':''}">Preço lido ${t}${n>2?': confirma antes de ires':''}</small>`}
// posto da ficha onde está este elemento: dois postos com o mesmo nome e morada (ex.: um DC e um AC) têm a mesma key, e KM só guarda o último
const rDe=(el,k)=>{const p=el.closest('.pp');return p&&p._r||KM.get(k)};
function pop(r){PR=r;
  const f=FAV.has(key(r)),d=dist(r);
  return `<div class="xp">${lidoTxt(r)}${aviso(r)}${custoHtml(r,(mb(r)||{}).j)}${d!=null?`<div class="xd">📍 A ${fk(d)} de ti (em linha reta)</div>`:''}<div class="xocw" data-k="${esc(key(r))}">${ocHtml(r)}</div><div class="xh" data-k="${esc(key(r))}">${hist(r)}</div>`+
    `<button type="button" class="xfb" data-k="${esc(key(r))}" aria-pressed="${f}">${f?'★ Favorito':'☆ Favorito'}</button><button type="button" class="xlgb">⚡ Carreguei aqui</button><button type="button" class="xwat" data-k="${esc(key(r))}">${WAT.has(key(r))?'🔔 À espera que fique livre… (tocar para parar)':'🔔 Avisar quando ficar livre'}</button><button type="button" class="xshb" data-k="${esc(key(r))}">📤 Partilhar este posto</button>${regForm(r)}</div>`;
}
// ---- perto de ti: os 3 postos que mais compensam (custo da carga + energia e tempo da ida e volta), com os filtros ativos
const MEK='ev-me';let MEV=false;
const meGuarda=()=>{MEV=false;try{localStorage.setItem(MEK,JSON.stringify([+ME.lat.toFixed(3),+ME.lon.toFixed(3),Date.now()]))}catch(e){}};
const vistaPt=()=>map.fitBounds(CONT,{animate:false});
function perto(){const B=cur.filter(([r])=>ep(r)!=null&&uso(r)&&r[16]!=='O').map(([r,i])=>({r,i,d:dist(r)})),ck=carK(),kk=2*1.3*(consUse(ck)/100*hpOf(ck)+(+S.tv||0)/50);
  for(const R of [25,50]){const L_=B.filter(x=>x.d<=R).map(x=>{const b=custo(x.r,x.i);return b?{...x,c:b.c,t:b.s.tot,v:b.s.tot+x.d*kk}:null}).filter(Boolean);if(L_.length>=3||R===50)return L_.sort((a,b)=>a.v-b.v).slice(0,3)}}
function ptFill(){const b=$('xpt');if(!b)return;
  if(RT.off){b.hidden=true;return}b.hidden=false;
  if(!ME){b.innerHTML='<button type="button" class="xptg" data-loc="1">📍 Mostrar os 3 postos que mais compensam perto de ti</button>';return}
  const L_=perto();b.innerHTML=`<p>${MEV?'Perto da tua última localização':'O que mais compensa perto de ti'} <small>${esc(XV[carK()].n.replace(/ \(.*/,''))}, ${S.sa}→${S.sb} %</small>${MEV?' <button type="button" class="xptl" data-loc="1">Atualizar</button>':''}</p>`+
    (L_.length?`<div class="xptr">${L_.map(x=>`<button type="button" data-pt="${x.i}"><i style="background:${colorOf(x.r)}"></i><span><b>${esc(x.r[0])}</b><small>a ${fk(x.d)} · ${tomN(x.c)}, ${eur(peC(x.c))}/kWh${cdT(x.c)}</small></span><em>${eur(x.t)}</em></button>`).join('')}</div>`:'<p class="xptn">Nenhum posto a menos de 50 km com estes filtros.</p>')}
document.addEventListener('click',e=>{const t=e.target.closest&&e.target.closest('#xpt button');if(!t)return;if(t.dataset.loc){locate(true);return}
  const mk=marks[+t.dataset.pt];if(!mk)return;if(!map.hasLayer(mk))mk.addTo(map);map.setView(mk.getLatLng(),15);mk.openPopup();if(innerWidth<=900)$('map').scrollIntoView({behavior:'smooth',block:'start'})});
// ao abrir: se a localização já está autorizada usa-a sem perguntar; senão, a última conhecida; senão, Portugal
const pertoOrd=()=>{if(S.ord==='p'){S.ord='d';if($('xord'))$('xord').value='d'}};
function vistaIni(){if(location.hash.length>2)return;vistaPt();
  try{const v=JSON.parse(localStorage.getItem(MEK)||'null');if(v&&isFinite(v[0])&&isFinite(v[1])&&Date.now()-v[2]<30*864e5){ME={lat:v[0],lon:v[1]};MEV=true;map.setView([ME.lat,ME.lon],11,{animate:false});pertoOrd()}}catch(e){}
  let mex=false;map.once('dragstart zoomstart',()=>mex=true);if(MEV)setTimeout(()=>mex=false,400);
  if(navigator.geolocation&&navigator.permissions&&navigator.permissions.query)navigator.permissions.query({name:'geolocation'}).then(q=>{if(q.state!=='granted')return;
    navigator.geolocation.getCurrentPosition(p=>{const o=ME;ME={lat:p.coords.latitude,lon:p.coords.longitude,acc:p.coords.accuracy};meGuarda();drawMe();if(!document.querySelector('.leaflet-popup')&&!RT.off&&(!mex||!o))map.setView([ME.lat,ME.lon],11,{animate:false});pertoOrd();render()},()=>{},{timeout:10000,maximumAge:300000})}).catch(()=>{})}
// quantos postos se veem e o botão para limpar os filtros
function filtN(){let n=0;const dc={p:true,a:true,g:true,c:true,s:false};for(const k in dc)if(!!st.cat[k]!==dc[k])n++;
  if(st.mx<MXA)n++;if(($('loc')?$('loc').value:st.loc||'').trim())n++;if(!allK())n++;if(OPS)n++;if(st.na)n++;if(st.es>0)n++;if(st.ch)n++;if(S.ocf)n++;return n}
function nFill(){const s=$('n');if(!s||!P.length)return;let b=$('xlf');if(!b){b=document.createElement('p');b.id='xlf';b.className='xlfp';s.closest('.cnt').append(b);b.addEventListener('click',e=>{if(e.target.closest('button'))limpaF()})}
  const n=filtN()+(S.fo?1:0),t=P.filter(r=>catOf(r)!=='s').length;b.hidden=!n||!!(RT.off&&(!S.rf||(RT.mos&&!RT.todos)));if(n)b.innerHTML=`<span>${S.fo&&n===1?'Só os favoritos':`${n} ${n===1?'filtro ligado':'filtros ligados'}`}, de ${t.toLocaleString('pt-PT')} postos</span> <button type="button">Limpar filtros</button>`}
function limpaF(){st.cat={p:true,a:true,g:true,c:true,s:false};st.mx=MXA;st.loc='';if($('loc'))$('loc').value='';S.kc={ac:true,dc:true,hp:true};OPS=null;st.na=false;st.es=0;st.ch=false;HS=null;if($('hd'))$('hd').value='';S.fo=false;S.ocf=false;if($('oc-f'))$('oc-f').checked=false;
  kSync();favSync();opFill();sv();sync();st.shown=60;render();fCount()}
function aposRender(){ptFill();nFill();if($('xfvb'))$('xfvb').textContent=cur.length===1?'Ver 1 posto':`Ver ${cur.length.toLocaleString('pt-PT')} postos`;if(RT.off&&RT.mos&&RT.todos)$('ls').insertAdjacentHTML('afterbegin',rotaLs())}
// ---- localizacao
function toast(t){let el=document.querySelector('.xtoast');if(!el){el=document.createElement('div');el.className='xtoast';el.setAttribute('role','status');$('map').parentNode.appendChild(el)}el.textContent=t;el.hidden=false;clearTimeout(el._t);el._t=setTimeout(()=>el.hidden=true,6000)}
function drawMe(){if(!meL){map.createPane('xme').style.zIndex=450;meL=L.layerGroup().addTo(map)}meL.clearLayers();const rr=L.svg({pane:'xme'});
  if(ME.acc&&ME.acc<5000)L.circle([ME.lat,ME.lon],{radius:ME.acc,renderer:rr,color:'#0b57d0',weight:1,fillOpacity:.08,interactive:false}).addTo(meL);
  L.circleMarker([ME.lat,ME.lon],{radius:8,renderer:rr,color:'#fff',weight:3,fillColor:'#0b57d0',fillOpacity:1,interactive:false}).addTo(meL)}
function locate(center){
  if(!navigator.geolocation){toast('Este browser não dá a localização.');return}
  GB&&GB.classList.add('busy');toast('A obter a tua localização…');
  navigator.geolocation.getCurrentPosition(p=>{GB&&GB.classList.remove('busy');
    ME={lat:p.coords.latitude,lon:p.coords.longitude,acc:p.coords.accuracy};meGuarda();drawMe();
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
  $('xpm').value=S.pm;$('xrff').checked=!!S.rf;$('xtv').value=S.tv;
  $('xord').value=S.ord==='d'?'p':S.ord;if(S.ord==='d')S.ord='p';
  $('xcar').value=S.car;$('xsa').value=S.sa;$('xsb').value=S.sb;cfgFill();alFill();logFill();sySync();syPull();setTimeout(consRota,500);nbFill();vlFill();dtFill();carFill();diaFill();try{document.documentElement.dataset.letra=localStorage.getItem('ev-letra')||'';if(!localStorage.getItem('ev-tema')&&matchMedia('(prefers-color-scheme: dark)').matches&&$('tm'))$('tm').click()}catch(_){}vistaIni();abrirLink();addEventListener('hashchange',abrirLink);{const LG=L.Control.extend({options:{position:'bottomleft'},onAdd(){const d=L.DomUtil.create('div','xleg');d.innerHTML=`<b>€/kWh</b> <span><i style="background:${COR.g}"></i>0</span> <span><i style="background:${COR.b}"></i>até 0,20</span> <span><i style="background:${COR.m}"></i>0,20 a 0,45</span> <span><i style="background:${COR.c}"></i>mais de 0,45</span>`;return d}});new LG().addTo(map)}$('xlgcr')&&($('xlgcr').value=carK());
  const GC=L.Control.extend({options:{position:'topleft'},onAdd(){const b=L.DomUtil.create('button','xgeo');b.type='button';b.title='Mostrar onde estou e ordenar pelos postos mais perto';b.setAttribute('aria-label','Mostrar onde estou');b.innerHTML='<span>◎</span>';L.DomEvent.disableClickPropagation(b);b.addEventListener('click',()=>locate(true));GB=b;return b}});
  new GC().addTo(map);
  {const c=new Map();P.forEach(r=>{const k=kpre(r);c.set(k,(c.get(k)||0)+1)});HD=new Set([...c].filter(e=>e[1]>1).map(e=>e[0]))}
  const hp=fetch('precos.json',{cache:'no-cache'}).then(x=>x.ok?x.json():null).catch(()=>null);
  fetch('historico.csv',{cache:'no-cache'}).then(x=>x.ok?x.text():'').then(async t=>{
    HP=await hp;const m=new Map();let d0='';
    t.replace(/^\uFEFF/,'').split(/\r?\n/).slice(1).filter(Boolean).map(csvl).forEach(c=>{if(!/^\d{4}-\d\d-\d\d$/.test(c[0]))return;if(!d0||c[0]<d0)d0=c[0];
      const k=c[2]+'|'+c[3]+'|'+c[4];if(!m.has(k))m.set(k,[]);m.get(k).push([c[0],c[1],pf(c[7]),pf(c[8])])});
    m.forEach(v=>v.sort((a,b)=>a[0]<b[0]?-1:a[0]>b[0]?1:0));H=m;H0=d0;hUpd()}).catch(()=>{H=new Map();hUpd()});
}
function hUpd(){document.querySelectorAll('.xh[data-k]').forEach(el=>{const r=rDe(el,el.dataset.k);if(r){el.innerHTML=hist(r);const d=el.closest('.xhd2');if(d){d.querySelector('em').textContent=histR(r);d.open=!!d.querySelector('svg')}}})}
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
$('xlr').addEventListener('click',()=>{const ck=$('xcar').value;S.loss[ck]=LD[ck].slice();S.hpc[ck]=0.15;S.hkc[ck]=7.4;cfgFill();cfgRead()});
document.addEventListener('click',e=>{const d=$('xcfp');if(d&&d.open&&!d.classList.contains('xin')&&!d.contains(e.target))d.open=false});
$('xpm').addEventListener('change',e=>{S.pm=e.target.value;sv()});
$('xrff').addEventListener('change',e=>{S.rf=e.target.checked;sv();if(RT.off)$('rgo').click()});
$('xtv').addEventListener('change',e=>{S.tv=Math.max(0,parseFloat(String(e.target.value).replace(',','.'))||0);sv()});
$('xall').addEventListener('change',e=>{const i=e.target,k=i.dataset.ak;if(!k)return;const a=S.al[k]||(S.al[k]={});
  if(i.dataset.f==='l'){const v=parseFloat(String(i.value).replace(',','.'));a.l=isNaN(v)?null:v}else if(i.dataset.f==='lv')a.lv=i.checked;else a.o=i.checked;sv()});
$('xalc').addEventListener('click',async()=>{const t=alCsv();try{await navigator.clipboard.writeText(t);$('xalm').textContent='Copiado. Agora cola no alertas.csv do GitHub.'}
  catch(e){$('xalt').hidden=false;$('xalt').value=t;$('xalt').select();$('xalm').textContent='Seleciona o texto abaixo e copia-o.'}});
$('xal').addEventListener('toggle',()=>{if($('xal').open)alFill()});
$('xinst').addEventListener('click',instalar);
map.on('popupopen',()=>{if(!OC)ocLoad().then(ocUpd)});
document.addEventListener('click',e=>{const t=e.target;
  if(t.closest('.xlgb')){const f=t.closest('.xp').querySelector('.xlg');if(f){f.hidden=!f.hidden;if(!f.hidden){regCalc(f);f.querySelector('.xlgk').focus()}}return}
  if(t.closest('.xlgs')){regSave(t.closest('.xlg'));return}
  if(!$('xlgl').contains(t))return;
  const d=t.closest('button[data-del]');if(d){const s=S.log[+d.dataset.del];if(s&&confirmar(d)){S.log.splice(+d.dataset.del,1);LGE=-1;sv();logFill()}return}
  const ed=t.closest('button[data-ed]');if(ed){LGE=+ed.dataset.ed;logFill();return}
  if(t.closest('button[data-cx]')){LGE=-1;logFill();return}
  const sb=t.closest('button[data-sv]');if(sb){const li=sb.closest('li'),s=S.log[+sb.dataset.sv];if(!s)return;
    const kwh=nf(li.querySelector('.xe-k').value),c=nf(li.querySelector('.xe-c').value);if(!kwh||kwh<=0||c==null){toast('Preenche os kWh e o custo.');return}
    s.d=li.querySelector('.xe-d').value||s.d;s.casa=li.querySelector('.xe-h').checked;const n=li.querySelector('.xe-n').value.trim();s.n=s.casa?'Casa':(n||s.n);s.f=li.querySelector('.xe-f').value.trim();s.kwh=kwh;s.c=c;s.car=li.querySelector('.xe-car').value;{const km=nf(li.querySelector('.xe-km').value);if(km)s.km=km;else delete s.km}
    S.log.sort((a,b)=>a.d<b.d?-1:1);LGE=-1;sv();logFill();toast('Registo atualizado.')}});
$('xlgl').addEventListener('toggle',e=>{const d=e.target;if(d.classList&&d.classList.contains('xlgm'))LGO.set(d.dataset.m,d.open)},true);
// apagar pede um segundo toque (sem janelas de confirmação)
function confirmar(b){if(b.dataset.ok){return true}b.dataset.ok=1;b.dataset.t0=b.textContent;b.textContent='Apagar mesmo?';b.classList.add('xdel');setTimeout(()=>{if(b.isConnected){delete b.dataset.ok;b.textContent=b.dataset.t0||'✕';b.classList.remove('xdel')}},3000);return false}
$('xlgl').addEventListener('change',e=>{const i=e.target;if(i.id==='xsolk'||i.id==='xsolp'){const v=nf(i.value);if(v!=null&&v>=0){S.sol[i.id==='xsolk'?'kwp':'pct']=Math.min(i.id==='xsolp'?100:30,v);sv();logFill()}return}if(i.id==='xfut'||i.id==='xfup'||i.classList.contains('xful')){const v=nf(i.value);if(i.id==='xfut')S.fuel.t=i.value;else if(i.id==='xfup'){if(v>0)S.fuel.px=v;else delete S.fuel.px}else if(v>0){(S.fuel.lc=S.fuel.lc||{})[i.dataset.c]=v}sv();logFill();return}});
document.addEventListener('click',e=>{const b=e.target.closest('.xcu');if(!b)return;const ck=b.dataset.ck,c=consumo(ck);if(!c.cb)return;S.cons[ck]=Math.round(c.cb*10)/10;sv();consRota();toast(`Rotas do ${CN[ck]} passam a usar ${String(S.cons[ck]).replace('.',',')} kWh/100 km.`)});
function consRota(){const r=$('rcar'),c=$('rcs');if(!r||!c)return;const v=S.cons[r.value];if(v){c.value=v;c.dispatchEvent(new Event('input',{bubbles:true}))}}
$('rcar')&&$('rcar').addEventListener('change',()=>setTimeout(consRota,0));
$('xlgl').addEventListener('change',e=>{if(e.target.id!=='xref')return;const v=nf(e.target.value);if(v!=null&&v>=0){S.ref=v;sv();logFill()}});
$('xlgcs').addEventListener('click',()=>{const kwh=nf($('xlgck').value);if(!kwh||kwh<=0){toast('Indica os kWh do carregamento em casa.');return}
  const c=nf($('xlgcc').value),km=nf($('xlgckm').value),ck=$('xlgcr').value;const so=$('xlgcso')&&$('xlgcso').checked;const s={d:$('xlgcd').value||hojeL(),n:so?'Casa (solar)':'Casa',casa:true,kwh,c:so?0:c==null?Math.round(kwh*hpOf(ck)*100)/100:c,f:so?'Solar':'Casa',car:ck};if(so)s.solar=true;if(km)s.km=km;S.log.push(s);$('xlgckm').value='';S.log.sort((a,b)=>a.d<b.d?-1:1);sv();logFill();$('xlgck').value='';$('xlgcc').value='';toast(s.solar?'Carregamento solar registado (0 €).':'Carregamento em casa registado.')});
$('xlgck').addEventListener('input',()=>{const k=nf($('xlgck').value);$('xlgcc').placeholder=$('xlgcso')&&$('xlgcso').checked?'0 (solar)':k?(k*S.hp).toFixed(2):''});
document.addEventListener('change',e=>{if(e.target.id!=='xlgcso')return;const so=e.target.checked;$('xlgcc').disabled=so;$('xlgcc').value='';$('xlgcc').placeholder=so?'0 (solar)':'automático';if(so&&$('xlgcr'))$('xlgcr').value='ford'});
$('xlge').addEventListener('click',()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\uFEFF'+logCsv()],{type:'text/csv;charset=utf-8'}));a.download='carregamentos.csv';document.body.appendChild(a);a.click();setTimeout(()=>{URL.revokeObjectURL(a.href);a.remove()},1000)});
$('xlgi').addEventListener('change',async e=>{const f=e.target.files[0];if(!f)return;const n=logImport(await f.text());toast(n+' carregamentos importados.');e.target.value=''});
$('xlgp').addEventListener('toggle',()=>{if($('xlgp').open){$('xlgcd').value=hojeL();logFill()}});
$('xmcb').addEventListener('click',mcOpen);$('xmcx').addEventListener('click',mcClose);
document.addEventListener('click',e=>{const b=e.target.closest('.xfb');if(!b)return;const k=b.dataset.k;if(FAV.has(k))FAV.delete(k);else FAV.add(k);const f=FAV.has(k);
  b.setAttribute('aria-pressed',f);b.textContent=(f?'★':'☆')+(b.closest('.xph')?'':' Favorito');sv();favSync();alFill();if(S.fo)render();else list()});
document.addEventListener('change',e=>{const i=e.target;if(i.type!=='radio'||!i.closest('.xc'))return;const box=i.closest('.xc'),r=rDe(box,box.dataset.k);if(!r)return;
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
function cfgFill(){const ck=$('xcar').value||carK();$('xhp').value=hpOf(ck);$('xhk').value=hkOf(ck);$('xlcn').textContent=XV[ck].n;document.querySelectorAll('.xlcn2').forEach(x=>x.textContent=XV[ck].n.replace(/ \(.*/,''));
  $('xll').innerHTML=LB.map((t,k)=>`<label>${t} <input type="number" min="0" max="40" step="0.5" data-l="${k}" value="${S.loss[ck][k]}" inputmode="decimal"> %</label>`).join('')}
function cfgRead(){const ck=$('xcar').value||carK(),n=(v,d)=>{const x=parseFloat(String(v).replace(',','.'));return isNaN(x)?d:x};
  S.hpc[ck]=Math.max(0,Math.min(2,n($('xhp').value,0.15)));S.hkc[ck]=Math.max(1,Math.min(22,n($('xhk').value,7.4)));
  $('xll').querySelectorAll('input').forEach(i=>{S.loss[ck][+i.dataset.l]=Math.max(0,Math.min(40,n(i.value,LD.ford[+i.dataset.l])))});
  CT='';sv();if(S.ord==='c'){st.shown=60;render()}else list()}
// ---- preço fora do normal: muito acima do habitual do operador, ou subida grande desde a recolha anterior
let MED=null;
function medianas(){MED=new Map();const g=new Map();P.forEach(r=>{if(r[7]!=null&&r[7]>0){if(!g.has(r[4]))g.set(r[4],[]);g.get(r[4]).push(r[7])}});
  g.forEach((v,k)=>{if(v.length>=5){v.sort((a,b)=>a-b);MED.set(k,v[v.length>>1])}})}
function anom(r){if(!MED)medianas();const p=r[7];if(p==null)return '';
  const a=r[15];if(typeof a==='number'&&a>0&&p>=a*1.25&&p-a>=0.05)return `subiu ${Math.round((p/a-1)*100)} % desde a recolha anterior (era ${eur(a)})`;
  const m=MED.get(r[4]);if(m&&p>=m*1.5&&p-m>=0.15)return `${Math.round((p/m-1)*100)} % acima do habitual da ${r[4]} (${eur(m)}/kWh)`;return ''}
const aviso=r=>{const o=[],x=anom(r);if(r[16]==='O')o.push('⚠️ Posto fora de serviço na última leitura');if(x)o.push('⚠️ Preço da Electroverse fora do normal: '+x);return o.length?`<div class="xav">${o.map(esc).join('<br>')}</div>`:''};
// ---- planeador: conta com todos os postos do caminho (os filtros do mapa só com S.rf) e carrega só o necessário;
// ganha o menor total de carga + valor do tempo + desvio, por isso, com custos parecidos, fica o mais perto do caminho
const VL=()=>!!(S.vl&&S.vl.on),VLD=3;
// tomadas que contam numa rota: servem no carro, têm preço, cumprem os filtros (se S.rf) e a viagem longa, e não estão avariadas
const catC=c=>(c.cd?c.zero:c.p===0)?(c.fee?'a':'g'):peC(c)<0.20?'p':'c';
const tomOk=c=>c.p!=null&&(!VL()||c.kw>=S.vl.kw)&&(!S.rf||((st.mx>=MXA||peC(c)<=st.mx+1e-9)&&st.cat[catC(c)]&&(!st.na||!c.fee)&&(allK()||S.kc[cls(c)])));
function morta(i,c){const F=RT.fs&&RT.fs.get(i);if(!F)return false;const m=F.filter(f=>c.ap?f.kw===c.kw:f.f===c.f&&(!f.kw||!c.kw||Math.abs(f.kw-c.kw)<1));
  return m.length>0&&m.every(f=>f.st!=='AVAILABLE'&&f.st!=='CHARGING')&&(st.es==2||m.some(f=>f.st==='OUTOFORDER'))}
const tomadas=(r,i)=>{const V=XV[$('rcar').value];return V?connsB(r,$('rcar').value).filter(c=>serve(c,V)&&tomOk(c)&&!morta(i,c)):[]};
const igual=(a,b)=>a.f===b.f&&a.kw===b.kw&&a.p===b.p&&a.fee===b.fee&&a.mn===b.mn;
const tomN=c=>esc(c.f)+(c.kw?' '+c.kw.toLocaleString('pt-PT')+' kW':'');
// postos a mostrar com uma rota: as paragens e as alternativas ou, a pedido (RT.todos), todos os do caminho
function rotaF(){if(!RT.off)return null;if(RT.mos&&!RT.todos)return RT.mos.map(i=>[P[i],i]);if(S.rf)return null;const car=XV[$('rcar').value];
  return P.map((r,i)=>[r,i]).filter(([r,i])=>RT.off[i]<=RT.dv&&ep(r)!=null&&uso(r)&&!(RT.bad&&RT.bad.has(i))&&(!car||tomadas(r,i).length)).sort((x,y)=>RT.at[x[1]]-RT.at[y[1]])}
// carga de a% a L% numa paragem, com a melhor tomada por custo e tempo; x.alt = tomadas do mesmo posto mais baratas ou mais rápidas
function tomar(stops){const ck=$('rcar').value,V=XV[ck],tv=Math.max(0,S.tv||0);RT.tk={};if(!V)return;
  stops.forEach(x=>{const T=connsB(x.r,ck).filter(c=>serve(c,V)&&c.p!=null&&!morta(x.i,c)).map(c=>({c,s:sim(c,V,x.ch,x.L,ck)})),v=q=>q.s.tot+tv*q.s.h;
    x.tk=T.filter(q=>tomOk(q.c)).sort((p,q)=>v(p)-v(q))[0]||null;
    x.alt=x.tk?T.filter(q=>q!==x.tk&&!q.c.su&&(q.s.tot<x.tk.s.tot-.005||q.s.h<x.tk.s.h-1/60)).sort((p,q)=>p.s.tot-q.s.tot):[];if(x.tk)RT.tk[x.i]=x.tk.c})}
// texto de uma paragem: preço, bateria, tempo e custo são sempre os da mesma tomada
function parTxt(x){const t=x.tk;if(!t)return '';const pr=c=>`${eur(c.p)}/kWh`+(c.mn?` + ${eur(c.mn)}/min`:'')+(c.fee?` + ${eur(c.fee)} ativação`:'')+cdT(c);
  return ` · <b>${tomN(t.c)}: ${pr(t.c)}</b> · carregas de ${Math.round(x.ch)} a ${Math.round(x.L)} %, ~${fmin(t.s.h)}, <b>≈ ${eur(t.s.tot)}</b>`+
    x.alt.map(q=>{const d=q.s.tot-t.s.tot;return `<small class="xalt">No mesmo posto, ${tomN(q.c)} a ${pr(q.c)}: ≈ ${eur(q.s.tot)} (${d<0?'menos '+eur(-d):'mais '+eur(d)}), ~${fmin(q.s.h)}${tomOk(q.c)?'':VL()&&q.c.kw<S.vl.kw?' · abaixo da potência pedida':' · fora dos teus filtros'}</small>`}).join('')}
const DVK=1.3,CMIN=5;// estrada por km em linha reta; carga mínima de uma paragem, em pontos de bateria
function pick(total,first,au){
  const ck=$('rcar').value,V=XV[ck];if(!V)return null;
  const b0=Math.min(100,Math.max(1,num('rb0',80))),bm=Math.min(60,Math.max(0,num('rbm',10))),bc=Math.min(100,Math.max(bm+10,num('rbc',80)));
  if(total<=first)return {stops:[],gap:null};
  const kp=au/(bc-bm),tv=Math.max(0,S.tv||0),CV={};
  const tab=c=>{const dc=isDC(c),k=dc+'|'+c.kw;if(CV[k])return CV[k];const E=new Float64Array(101),H=new Float64Array(101);
    for(let s=0;s<100;s++){const x=carga(ck,dc,c.kw,s,s+1);E[s+1]=E[s]+x.E;H[s+1]=H[s]+x.h}return CV[k]={E,H}};
  const at=(A,s)=>{const k=Math.max(0,Math.min(99,Math.floor(s)));return A[k]+(A[k+1]-A[k])*(Math.max(0,Math.min(100,s))-k)};
  // desvio (ida e volta): tempo a 40 km/h, energia e 0,15 €/km; em «mais perto da rota» pesa muito mais
  const kd=2*DVK*(tv/40+V.kwh/kp/100*.4+.15)+(S.pm==='p'?5:0),par=.5+tv/6;
  const custoEm=(x,a,L)=>{let b=Infinity;for(const q of x.cs){const h=at(q.H,L)-at(q.H,a),v=q.c.p*(at(q.E,L)-at(q.E,a))+q.c.fee+(q.c.mn*60+tv)*h;if(v<b)b=v}return b+x.off*kd+par};
  let C=cur.filter(([r,i])=>ep(r)!=null&&uso(r)&&RT.off[i]<=(VL()?Math.min(RT.dv,VLD):RT.dv)).map(([r,i])=>({r,i,km:RT.at[i],off:RT.off[i],cs:tomadas(r,i).map(c=>({c,...tab(c)}))})).filter(x=>x.cs.length);
  // por troço do caminho ficam só os melhores: chega para escolher e mantém a conta rápida
  if(C.length>400){const G=new Map(),pt=Math.max(5,total/40);C.forEach(x=>{x.v0=custoEm(x,30,45);x.v1=custoEm(x,30,70);const k=Math.floor(x.km/pt);if(!G.has(k))G.set(k,[]);G.get(k).push(x)});
    const F=new Set();for(const g of G.values())['v0','v1','off'].forEach((k,n)=>g.sort((a,b)=>a[k]-b[k]).slice(0,n===2?2:6).forEach(x=>F.add(x)));C=[...F]}
  C.sort((a,b)=>a.km-b.km);
  const N=C.length,nos=C.map(()=>new Map());let fim=null,far=0;
  const poe=(j,a,v,de,L)=>{const k=Math.round(a),o=nos[j].get(k);if(!o||v<o.v)nos[j].set(k,{j,a,v,de,L})};
  for(let j=0;j<N;j++){const a=b0-(C[j].km+DVK*C[j].off)/kp;if(a>=bm)poe(j,a,0,null,b0)}
  for(let i=0;i<N;i++)for(const n of nos[i].values()){const y=C[i];far=Math.max(far,y.km);
    const nf=bm+(total-y.km+DVK*y.off)/kp;if(nf<=bc){const L=Math.max(nf,n.a+CMIN);if(L<=100){const v=n.v+custoEm(y,n.a,L);if(!fim||v<fim.v)fim={v,n,L}}}
    if(fim&&n.v>=fim.v)continue;
    let cheio=null;
    for(let j=i+1;j<N;j++){const x=C[j],d=(x.km-y.km+DVK*(y.off+x.off))/kp;if(x.km-y.km>au)break;if(bm+d>bc)continue;
      const L=Math.max(bm+d,n.a+CMIN);if(L<=bc)poe(j,L-d,n.v+custoEm(y,n.a,L),n,L);
      if(bc>n.a+CMIN&&bc>L){if(cheio==null)cheio=n.v+custoEm(y,n.a,bc);poe(j,bc-d,cheio,n,bc)}}}
  if(!fim)return {stops:[],gap:[far,far+(far?au:first)]};
  const stops=[];for(let n=fim.n,L=fim.L;n;L=n.L,n=n.de){const x=C[n.j];stops.unshift({r:x.r,i:x.i,km:x.km,off:x.off,sc:0,ch:n.a,L})}
  // alternativas: outro posto no lugar de uma paragem, com o resto da viagem igual
  RT.alts=stops.map((s,k)=>{const an=stops[k-1],de=stops[k+1],vis=new Set(stops.map(x=>x.r[12]+','+x.r[13]));
    return C.map(x=>{if(x.km<=(an?an.km:-1)||x.km>=(de?de.km:Infinity))return null;const d=(x.km-(an?an.km:0)+DVK*(x.off+(an?an.off:0)))/kp;
      let a=(an?an.L:b0)-d;if(a<bm){if(!an||bm+d>bc)return null;a=bm}
      const nx=de?de.ch+(de.km-x.km+DVK*(de.off+x.off))/kp:bm+(total-x.km+DVK*x.off)/kp,L=Math.max(nx,a+CMIN);if(nx>bc||L>100)return null;
      return {r:x.r,i:x.i,km:x.km,off:x.off,ch:a,L,v:custoEm(x,a,L),de:k}}).filter(Boolean).sort((a,b)=>a.v-b.v).filter(x=>{const c=x.r[12]+','+x.r[13];if(vis.has(c))return false;vis.add(c);return true}).slice(0,stops.length>1?4:6)});
  return {stops,gap:null};
}
// depois de fixar as paragens: confirma as alternativas ao vivo e prepara a lista
async function rotaFim(stops,vivo){RT.mos=null;RT.todos=false;RT.nt=cur.length;RT.par=stops;if(!stops.length){RT.alts=[];return}
  const A=(RT.alts||[]).flat(),nv=A.filter(x=>!RT.fs.has(x.i)).slice(0,12);
  if(nv.length)(await vivo(nv,1)).forEach(i=>RT.bad.add(i));
  const tk={...RT.tk},tv=Math.max(0,S.tv||0),ord=x=>x.tk.s.tot+tv*x.tk.s.h+x.off*(.3+tv*.065)+(S.pm==='p'?5*x.off:0);tomar(A);Object.assign(RT.tk,tk);
  RT.alts=(RT.alts||[]).map(g=>g.filter(x=>x.tk&&!RT.bad.has(x.i)).sort((x,y)=>ord(x)-ord(y)));
  RT.mos=[...new Set([...stops,...RT.alts.flat()].map(x=>x.i))]}
// resultado da rota num cartão: onde parar, quanto tempo, quanto custa e «Navegar»; o resto fica em «Pormenores da rota»
function rotaCard(h,o){const er=(h.match(/<div class="err">.*?<\/div>/g)||[]).join(''),ps=(RT.par||[]).filter(x=>x.tk&&o.stops.includes(x)),so=(k,f)=>ps.reduce((a,x)=>a+f(x),0),hh=so(0,x=>x.tk.s.h),eu=so(0,x=>x.tk.s.tot),q=(b,t)=>`<span><b>${b}</b>${t}</span>`;
  h=h.replace(/<div class="err">.*?<\/div>/g,'').replace(/<div><a href="https:\/\/www\.google[^>]*>[^<]*<\/a><\/div>/,'');
  if(!o.car||o.gap)return er+h+`<div class="xrc"><a class="xrn xrg" style="margin-top:16px" href="${o.gm}" target="_blank" rel="noopener">Navegar</a></div>`;
  return er+`<div class="xrc"><p class="xrct">${q(o.km,'distância')}${q(fmin(o.seg/3600+hh),ps.length?`com ${fmin(hh)} a carregar`:'de viagem')}${ps.length?q('≈ '+eur(eu),ps.length>1?`em ${ps.length} paragens`:'1 paragem'):q('Sem paragens','a bateria chega')}${q(Math.round(o.fim)+' %','à chegada')}</p>`+
    ps.map((x,k)=>`<div class="xrcp"><b class="xrln">${k+1}</b><div><button type="button" data-s="${x.i}">${esc(x.r[0])}</button><small>${esc(x.r[3])} · km ${Math.round(x.km)}, a ${fk(x.off)} do caminho</small><em>${fmin(x.tk.s.h)} · ≈ ${eur(x.tk.s.tot)}</em><small>${tomN(x.tk.c)}${cdT(x.tk.c)}, de ${Math.round(x.ch)} a ${Math.round(x.L)} %</small></div><span class="xrnv"><a class="xrn" href="https://www.google.com/maps/dir/?api=1&travelmode=driving&destination=${x.r[12]},${x.r[13]}" target="_blank" rel="noopener" aria-label="Navegar até ${esc(x.r[0])} no Google Maps">Navegar</a>${wzA(x.r[12],x.r[13],'xrn')}</span></div>`).join('')+
    `<button type="button" class="xrna" data-nav-r="1">Navegar aqui</button><a class="xrn xrg" href="${o.gm}" target="_blank" rel="noopener">${ps.length?'Viagem toda no Google Maps':'Google Maps'}</a>${o.prox?wzA(o.prox.lat,o.prox.lon,'xrn xrwz',o.para?'Waze até à primeira paragem':'Waze'):''}${ps.length?'<p class="xrwn">«Navegar aqui» não tem trânsito nem radares, mas avisa em viagem se uma paragem ficar ocupada ou avariar. O Waze só leva um destino de cada vez.</p>':''}</div><details class="xsec xrd"><summary><span>Pormenores da rota</span><em></em></summary><div class="xsb">${h}</div></details>`}
function rotaLs(){if(!RT.off||!RT.mos)return null;if(RT.todos)return `<li class="xrlh"><button type="button" class="more" data-rtd="0">Mostrar só as paragens e alternativas</button></li>`;
  const li=(x,n,s)=>{const d=s&&s.tk?x.tk.s.tot-s.tk.s.tot:0;return `<li class="${n?'xrlp':''}"><button data-i="${x.i}">${opP(x.r)}<span class="nm">${n?`<b class="xrln">${n}</b>`:''}${star(x.r)}${esc(x.r[0])}</span><span class="pr">${eur(x.tk.s.tot)}<small class="xli">${n?'~'+fmin(x.tk.s.h):Math.abs(d)<.005?'o mesmo':(d>0?'mais ':'menos ')+eur(Math.abs(d))}</small></span><span class="mt"><span><span class="rk">km ${Math.round(x.km)}, a ${fk(x.off)} do caminho</span> · ${esc(x.r[3])}<br>${tomN(x.tk.c)}, ${eur(x.tk.s.tot/x.tk.s.kwh)}/kWh${cdT(x.tk.c)} · ${n?'':'~'+fmin(x.tk.s.h)+', '}de ${Math.round(x.ch)} a ${Math.round(x.L)} %</span></span></button></li>`};
  return RT.par.map((s,k)=>s.tk?`<li class="xrlh">${RT.par.length>1?`Paragem ${k+1}`:'Paragem'}</li>`+li(s,k+1)+(RT.alts[k]&&RT.alts[k].length?`<li class="xrlh">Alternativas${RT.par.length>1?' à paragem '+(k+1):''} <small>se preferires parar noutro sítio</small></li>`+RT.alts[k].map(x=>li(x,0,s)).join(''):''):'').join('')+
    (RT.nt>RT.mos.length?`<li><button type="button" class="more" data-rtd="1">Ver os ${RT.nt.toLocaleString('pt-PT')} postos do caminho</button></li>`:'')}
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('[data-rtd]');if(!b)return;RT.todos=b.dataset.rtd==='1';st.shown=60;render()});
function rsum(stops){
  const ck=$('rcar').value,V=XV[ck];if(!V||!stops.length)return '';
  const tv=Math.max(0,S.tv||0);let tot=0,cas=0,hh=0,n=0;
  stops.forEach(x=>{if(!x.tk)return;n++;tot+=x.tk.s.tot;hh+=x.tk.s.h;cas+=casa(ck,x.ch,x.L).tot});
  if(!n)return '';
  const df=tot-cas;
  return `<div class="xrs2"><b>💶 Custo estimado das paragens: ≈ ${eur(tot)}</b> · ~${fmin(hh)} a carregar · em casa a mesma energia custaria ${eur(cas)} (${df>=0?'pagas mais '+eur(df):'poupas '+eur(-df)})<br><small>${S.pm==='p'?'Escolhi as paragens mais perto do caminho.':`Escolhi pelo custo da carga${tv?`, o teu tempo (${eur(tv)}/h)`:''} e o desvio: com custos parecidos, fica a mais perto do caminho.`}</small></div>`;
}
// ---- alertas dos favoritos (ficheiro alertas.csv no GitHub; o aviso vai pela ntfy)
function alFill(){const ks=[...FAV].filter(k=>KM.has(k));$('xals').textContent=ks.length?`· ${ks.length} favoritos`:'· sem favoritos';
  $('xall').innerHTML=ks.length?'<table><thead><tr><th>Posto</th><th>Electroverse agora</th><th>Avisar abaixo de (€/kWh)</th><th>Se avariar</th><th>Quando ficar livre</th></tr></thead><tbody>'+ks.map(k=>{const r=KM.get(k),a=S.al[k]||{};
    return `<tr><td><b>${esc(r[0])}</b><br><small>${esc(r[3])} · ${esc(r[4])}</small></td><td>${r[7]==null?'—':eur(r[7])}${r[16]==='O'?' ⚠️':''}</td><td><input type="number" min="0" max="1" step="0.01" inputmode="decimal" data-ak="${esc(k)}" data-f="l" value="${a.l??''}" placeholder="—"></td><td><input type="checkbox" data-ak="${esc(k)}" data-f="o" ${a.o===false?'':'checked'}></td><td><input type="checkbox" data-ak="${esc(k)}" data-f="lv" ${a.lv?'checked':''}></td></tr>`}).join('')+'</tbody></table>'
    :'<p>Ainda não tens favoritos. Abre um posto no mapa e toca em ☆ Favorito.</p>'}
function alCsv(){const q=v=>/[;"\n]/.test(v)?'"'+String(v).replace(/"/g,'""')+'"':v;
  return 'nome;morada;codigo_postal;limite;avariado\n'+[...FAV].filter(k=>KM.has(k)).map(k=>{const r=KM.get(k),a=S.al[k]||{};return [r[0],r[1],r[2],a.l==null||a.l===''?'':String(a.l).replace('.',','),a.o===false?'0':'1'].map(q).join(';')}).join('\n')+'\n'}

// ---- pesquisa de posto por nome ou morada
const nrm=v=>String(v||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase();
function abrirPosto(i){const mk=marks[i];if(!mk)return;if(!map.hasLayer(mk))mk.addTo(map);window.XMAPA&&XMAPA();map.setView(mk.getLatLng(),16);mk.openPopup();if(innerWidth<=900)$('map').scrollIntoView({behavior:'smooth',block:'start'})}
function srch(){const q=nrm($('xsq').value).trim(),box=$('xsr');if(q.length<2){box.hidden=true;return}
  const w=q.split(/\s+/),R=[];for(let i=0;i<P.length&&R.length<8;i++){const r=P[i],t=nrm(r[0]+' '+r[1]+' '+r[2]+' '+r[3]+' '+r[4]);if(w.every(x=>t.includes(x)))R.push(i)}
  box.innerHTML=R.length?R.map(i=>{const r=P[i];return `<button type="button" role="option" data-pi="${i}"><b>${esc(r[0])}</b> <small>${esc(r[1])}, ${esc(r[3])} · ${ep(r)==null?'sem preço':eur(ep(r))+'/kWh '+cart(r)}</small></button>`}).join(''):'<p>Nenhum posto encontrado.</p>';box.hidden=false}
document.addEventListener('input',e=>{if(e.target.id==='xsq')srch()});
document.addEventListener('keydown',e=>{if(e.target.id==='xsq'&&e.key==='Enter'){const b=document.querySelector('#xsr button');if(b){e.preventDefault();b.click()}}if(e.target.id==='xsq'&&e.key==='Escape')$('xsr').hidden=true});
document.addEventListener('click',e=>{const b=e.target.closest('#xsr button[data-pi]');if(b){$('xsr').hidden=true;$('xsq').value=P[+b.dataset.pi][0];abrirPosto(+b.dataset.pi);return}if($('xsr')&&!e.target.closest('.xsrch'))$('xsr').hidden=true});
// ---- partilhar posto ou rota (link do site + texto pronto para WhatsApp)
const base=()=>location.origin+location.pathname;
function partilhar(titulo,texto,el){
  if(navigator.share&&matchMedia('(pointer:coarse)').matches){navigator.share({title:titulo,text:texto}).catch(()=>{});return}
  if(el)el.insertAdjacentHTML('afterend',`<div class="xshw"><a href="https://wa.me/?text=${encodeURIComponent(texto)}" target="_blank" rel="noopener">Enviar por WhatsApp</a> <small class="xshc"></small></div><textarea class="xsht" rows="6" readonly aria-label="Texto para partilhar">${esc(texto)}</textarea>`);
  try{navigator.clipboard.writeText(texto).then(()=>{const c=el&&el.parentNode.querySelector('.xshc');if(c)c.textContent='· texto copiado'},()=>{})}catch(_){}}
document.addEventListener('click',e=>{const b=e.target.closest('.xshb');if(!b)return;const r=rDe(b,b.dataset.k);if(!r)return;b.parentNode.querySelectorAll('.xshw,.xsht').forEach(x=>x.remove());
  const c=custo(r),bb=mb(r),t=`⚡ ${r[0]} (${r[3]})\n${r[1]}\nPreço: ${bb?eur(bb.pe)+'/kWh com '+bb.n+', tudo incluído':(r[7]==null?'sem preço':eur(r[7])+'/kWh')+(r[9]?' + ativação '+eur(+r[9]):'')} · ${r[4]}${c?`\nCarregar ${S.sa}→${S.sb} % (${XV[carK()].n.replace(/ \(.*/,'')}): ≈ ${eur(c.s.tot)}`:''}\nNavegar: https://www.google.com/maps/dir/?api=1&destination=${r[12]},${r[13]}\nNo mapa: ${base()}#p=${(+r[12]).toFixed(5)},${(+r[13]).toFixed(5)}`;
  partilhar(r[0],t,b)});
document.addEventListener('click',e=>{const b=e.target.closest('#xrsh');if(!b)return;const ro=$('ro').value.trim(),rd=$('rd').value.trim();if(!ro||!rd){toast('Traça uma rota primeiro.');return}
  b.parentNode.querySelectorAll('.xshw,.xsht').forEach(x=>x.remove());
  const vias=[...document.querySelectorAll('#rvs input')].map(x=>x.value.trim()).filter(Boolean),st_=[...document.querySelectorAll('#rst button[data-s]')].map(x=>x.textContent.trim()).filter(Boolean);
  const gm=document.querySelector('a[href*="maps/dir/?api=1&travelmode"]');
  const t=`🧭 Rota ${[ro,...vias,rd].join(' → ')}${st_.length?'\nParagens para carregar:\n'+st_.map((x,k)=>`${k+1}. ${x}`).join('\n'):''}${gm?'\nGoogle Maps: '+gm.href:''}\nNo mapa: ${base()}#r=${encodeURIComponent(JSON.stringify([ro,vias,rd]))}`;
  partilhar('Rota',t,b)});
// abrir um posto ou rota partilhados (#p=lat,lon ou #r=[...])
function abrirLink(){const h=decodeURIComponent(location.hash.slice(1));if(recLink(h))return;
  if(h.startsWith('p=')){const [la,lo]=h.slice(2).split(',').map(Number);let bi=-1,bd=1e9;P.forEach((r,i)=>{const d=Math.abs(r[12]-la)+Math.abs(r[13]-lo);if(d<bd){bd=d;bi=i}});if(bi>=0&&bd<0.001)setTimeout(()=>abrirPosto(bi),600)}
  else if(h.startsWith('r=')){try{const [ro,vias,rd]=JSON.parse(h.slice(2));$('ro').value=ro;$('rd').value=rd;const box=$('rvs');if(box&&Array.isArray(vias)&&vias.length){box.innerHTML='';vias.forEach(t=>{const n=document.createElement('input');n.className='rvi';n.placeholder='Paragem intermédia (opcional)';n.setAttribute('aria-label','Paragem intermédia');n.autocomplete='off';n.value=t;box.appendChild(n)})}
    const nb=document.querySelector('#xnav button[data-m=rt]');if(nb&&nb.getAttribute('aria-expanded')!=='true')nb.click();setTimeout(()=>rota(),300)}catch(e){}}}
// ---- aviso de preço baixo perto de mim (vai pelo telemóvel; a recolha diária compara)
if(!S.nb||typeof S.nb!=='object')S.nb={l:0.15,r:20};
function nbFill(){const n=S.nb,b=$('xnbx');if(!b)return;$('xnbl').value=n.l;$('xnbr').value=n.r;b.querySelector('#xnbs').textContent=n.lat!=null?`Centro: ${n.nome||(n.lat.toFixed(3)+', '+n.lon.toFixed(3))}`:'Ainda sem local: toca em 📍 Usar a minha localização.';$('xnbo').checked=!!n.on;secv('al2',n.on?`abaixo de ${eur(n.l)}`:'desligado')}
document.addEventListener('change',e=>{const i=e.target;if(!/^xnb[lro]$/.test(i.id))return;if(i.id==='xnbo')S.nb.on=i.checked;else{const v=nf(i.value);if(v!=null&&v>0)S.nb[i.id==='xnbl'?'l':'r']=v}sv();nbFill()});
document.addEventListener('click',e=>{if(!e.target.closest('#xnbg'))return;if(!navigator.geolocation){toast('Este browser não dá a localização.');return}
  navigator.geolocation.getCurrentPosition(p=>{S.nb.lat=+p.coords.latitude.toFixed(3);S.nb.lon=+p.coords.longitude.toFixed(3);S.nb.on=true;
    let bi=null,bd=1e9;P.forEach(r=>{const d=hav(S.nb.lat,S.nb.lon,r[12],r[13]);if(d<bd){bd=d;bi=r}});S.nb.nome=bi?bi[3]:'';sv();nbFill();toast('Guardado. O aviso usa este local (arredondado a ~100 m).')},()=>toast('Não foi possível obter a localização.'),{timeout:10000})});

// ---- carregador em casa: quanto falta para se pagar com o que poupas a carregar em casa
// S.wb[carro]={c custo, d mês da compra}; a versão antiga {c} era do Kia (o carregador Schneider é do Kia)
function wbOf(ck){if(!S.wb||typeof S.wb!=='object')S.wb={kia:{c:900}};if('c' in S.wb||'d' in S.wb){const {c,d,...o}=S.wb;S.wb={...o,kia:{c,d,...o.kia}}}return S.wb[ck]||{}}
function wbHtml(ck){const A=wbOf(ck),D=A.d||'',L_=S.log.filter(s=>ckOf(s)===ck),ca=L_.filter(s=>s.casa&&s.d.slice(0,7)>=D),fc=L_.filter(s=>!s.casa),fo=fc.length?fc:S.log.filter(s=>!s.casa);
  const kf=fo.reduce((a,s)=>a+s.kwh,0),pf_=kf?fo.reduce((a,s)=>a+s.c,0)/kf:null;
  let h=`<p><label>Custo do carregador e instalação <input type="number" id="xwbc" min="0" step="10" inputmode="decimal" value="${A.c??''}" placeholder="€"> €</label> <label>Comprado em <input type="month" id="xwbd" min="2010-01" max="${hojeD().slice(0,7)}" value="${D}"></label></p>`;
  if(!(A.c>0))return h+`<p><small>Se este carro tem carregador próprio, escreve o custo para veres quanto falta para se pagar.</small></p>`;
  if(pf_==null||!ca.length)return h+'<p><small>Para comparar, regista carregamentos em casa com este carro e pelo menos um fora.</small></p>';
  const pou=ca.reduce((a,s)=>a+s.kwh*pf_-s.c,0),d0=new Date(Date.now()-90*864e5).toISOString().slice(0,10),
    r3=ca.filter(s=>s.d>=d0).reduce((a,s)=>a+s.kwh*pf_-s.c,0)/3,falta=A.c-pou;
  const mes=m=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'long',year:'numeric'});
  if(pou<=0)return h+`<p>${D?`Desde ${mes(D)}, f`:'F'}ora de casa tens pago em média <b>${eur(pf_,3)}/kWh</b>, menos do que em casa (${eur(ca.reduce((a,s)=>a+s.c,0)/ca.reduce((a,s)=>a+s.kwh,0),3)}/kWh). Com estes preços, carregar em casa não poupa em relação aos postos, por isso não dá para calcular quando o carregador fica pago.</p>`;
  h+=`<p>${D?`Desde ${mes(D)}, a`:'A'} carregar este carro em casa já poupaste <b>${eur(pou)}</b> em relação ao que ${fc.length?'pagas com ele':'pagas'} em média fora (${eur(pf_,3)}/kWh).`;
  h+=falta<=0?` <b class="xmenos">O carregador de ${eur(A.c)} já está pago.</b></p>`:` Faltam <b>${eur(falta)}</b> para pagar o carregador de ${eur(A.c)}${r3>0.5?`: ao ritmo dos últimos 3 meses (~${eur(r3)}/mês), cerca de <b>${Math.ceil(falta/r3)} ${Math.ceil(falta/r3)===1?'mês':'meses'}</b>`:''}.</p>`;
  // meses entre a compra e o primeiro registo: só estimativa, à parte da conta feita com registos
  if(D&&falta>0){const m0=ca.reduce((a,s)=>s.d<a?s.d:a,'9').slice(0,7),n=mDif(D,m0),rt=pou/(mDif(m0,hojeD().slice(0,7))+1);
    if(n>0&&rt>0.5){const f2=falta-n*rt;h+=`<p><small>Os registos de casa só começam em ${mes(m0)}. Se nos ${n===1?'1 mês anterior':n+' meses anteriores'}, desde a compra, poupaste ao mesmo ritmo (~${eur(rt)}/mês), são mais ~${eur(n*rt)} e ${f2>0?`faltam ~${eur(f2)}`:'o carregador já estará pago'}. É uma estimativa.</small></p>`}}
  return h}
// ---- previsão do mês atual (ritmo dos dias que já passaram)
function prevHtml(){const now=new Date(),m=now.toISOString().slice(0,7),L_=S.log.filter(s=>s.d.slice(0,7)===m);if(!L_.length)return '';
  const dia=now.getDate(),tot=new Date(now.getFullYear(),now.getMonth()+1,0).getDate(),f=tot/Math.max(1,dia);
  const pg=L_.reduce((a,s)=>a+s.c,0),kw=L_.reduce((a,s)=>a+s.kwh,0),fo=L_.filter(s=>!s.casa),pf=fo.reduce((a,s)=>a+emCasa(s)-s.c,0);
  const km=L_.reduce((a,s)=>a+bat(s)/consUse(ckOf(s))*100,0),fu=L_.reduce((a,s)=>a+bat(s)/consUse(ckOf(s))*flOf(ckOf(s)),0)*fpM(m),ks=L_.filter(s=>s.solar).reduce((a,s)=>a+s.kwh*hpOf(ckOf(s)),0);
  const sg=v=>v>=0?`<b class="xmenos">+${eur(v)}</b>`:`<b class="xmais">−${eur(-v)}</b>`;
  return sec('prev','Previsão para este mês',`≈ ${eur(pg*f)}`,`<p>Até hoje (dia ${dia} de ${tot}): ${eur(pg)} em ${kw.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh. Ao mesmo ritmo, o mês fecha com ≈ <b>${eur(pg*f)}</b> gastos e ~${Math.round(km*f)} km${fo.length?`, poupança fora de casa ≈ ${sg(pf*f)}`:''}${ks?`, solar ≈ ${sg(ks*f)}`:''}, e vs ${FN[S.fuel.t]} ≈ ${sg((fu-pg)*f)}.</p>${dia<7?'<p><small>Ainda é cedo no mês: a previsão vai ficando mais certa.</small></p>':''}`)}
// ---- cópia de segurança (ficheiro) e reposição
function bkFile(){const d={app:'electro-carregadores',v:1,data:new Date().toISOString(),dados:syData(),rota:(()=>{try{return JSON.parse(localStorage.getItem('ev-rt2')||'null')}catch(e){return null}})(),tema:localStorage.getItem('ev-tema'),letra:localStorage.getItem('ev-letra')};
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(d,null,1)],{type:'application/json'}));a.download='electro-copia-'+new Date().toISOString().slice(0,10)+'.json';document.body.appendChild(a);a.click();setTimeout(()=>{URL.revokeObjectURL(a.href);a.remove()},1000)}
let BK=null;
document.addEventListener('change',async e=>{if(e.target.id!=='xbki')return;const f=e.target.files[0];e.target.value='';if(!f)return;const m=$('xbkm');
  try{const j=JSON.parse(await f.text());if(j.app!=='electro-carregadores'||!j.dados)throw 0;BK=j;const d=j.dados;
    m.innerHTML=`Cópia de ${new Date(j.data).toLocaleString('pt-PT')}: ${(d.log||[]).length} carregamentos, ${(d.fav||[]).length} favoritos, ${(d.rts||[]).length} rotas. <b>Substitui o que está neste aparelho.</b> <button type="button" id="xbkok" class="go">Repor</button> <button type="button" id="xbkno" class="cl">Cancelar</button>`}
  catch(_){BK=null;m.textContent='Este ficheiro não é uma cópia deste site.'}});
document.addEventListener('click',e=>{if(e.target.id==='xbkg'){bkFile();return}if(e.target.id==='xbkno'){BK=null;$('xbkm').textContent='';return}
  if(e.target.id!=='xbkok'||!BK)return;const d=BK.dados;SYF.forEach(k=>{if(k in d)S[k]=d[k]});FAV=new Set(Array.isArray(S.fav)?S.fav:[]);S.ts=Date.now();
  try{if(BK.rota)localStorage.setItem('ev-rt2',JSON.stringify(BK.rota));if(BK.tema)localStorage.setItem('ev-tema',BK.tema);if(BK.letra!=null)localStorage.setItem('ev-letra',BK.letra)}catch(_){}
  sv();$('xbkm').textContent='Cópia reposta. A recarregar…';setTimeout(()=>location.reload(),800)});

// ---- importar o histórico do carregador de casa (Schneider EVlink Home Smart, app Wiser Home: CSV dos últimos 30 dias)
let SCH=null;
const schSplit=(l,d)=>{const o=[];let c='',q=false;for(let i=0;i<l.length;i++){const ch=l[i];if(q){if(ch==='"'){if(l[i+1]==='"'){c+='"';i++}else q=false}else c+=ch}else if(ch==='"')q=true;else if(ch===d){o.push(c.trim());c=''}else c+=ch}o.push(c.trim());return o};
const schNum=v=>{v=String(v||'').replace(/\s|kwh|wh|€|eur/gi,'');if(/,\d{1,3}$/.test(v)&&!/\.\d{3},/.test(v))v=v.replace(/\./g,'').replace(',','.');else v=v.replace(/,/g,'');const x=parseFloat(v);return isNaN(x)?null:x};
function schData(v){v=String(v||'').trim();if(!v)return null;let m;
  if(/^\d{10,13}$/.test(v)){const t=+v*(v.length===10?1000:1);return new Date(t)}
  if((m=v.match(/^(\d{4})-(\d\d)-(\d\d)[T ](\d\d?):(\d\d)/)))return new Date(+m[1],m[2]-1,+m[3],+m[4],+m[5]);
  if((m=v.match(/^(\d{4})-(\d\d)-(\d\d)$/)))return new Date(+m[1],m[2]-1,+m[3],12,0);
  if((m=v.match(/^(\d\d?)[\/.-](\d\d?)[\/.-](\d{2,4})(?:[ ,T]+(\d\d?)[:h](\d\d))?/))){const y=+m[3]<100?2000+ +m[3]:+m[3];return new Date(y,m[2]-1,+m[1],m[4]?+m[4]:12,m[5]?+m[5]:0)}
  const t=Date.parse(v);return isNaN(t)?null:new Date(t)}
const loc16=d=>{const x=new Date(d.getTime()-d.getTimezoneOffset()*6e4);return x.toISOString().slice(0,16)};
function schLer(t){t=t.replace(/^\uFEFF/,'');const ls=t.split(/\r?\n/).filter(l=>l.trim());if(ls.length<2)return null;
  let hi=0;for(let i=0;i<Math.min(ls.length,10);i++){if(/(kwh|energ|date|data|début|debut|start|in[ií]cio)/i.test(ls[i])){hi=i;break}}
  const h=ls[hi],d=[';','\t',','].sort((a,b)=>h.split(b).length-h.split(a).length)[0],H=schSplit(h,d).map((x,i)=>/@/.test(x)?'coluna '+(i+1):x),R=ls.slice(hi+1).map(l=>schSplit(l,d)).filter(r=>r.length>1);
  const f=re=>H.findIndex(x=>re.test(x));
  const sm=S.schm&&S.schm.h===H.join('|')?S.schm:null;
  let ci=f(/(in[ií]cio|start|d[ée]but|^data|^date|data.*hora|date.*heure)/i);if(ci<0)ci=f(/(data|date|hora|heure|time)/i);
  let ki=f(/(kwh|energ|énerg|consum|consom)/i);let ui=f(/(custo|co[uû]t|cost|pre[çc]o|prix|price|€|eur)/i);
  const fi=H.findIndex((x,i)=>i!==ci&&/(^fim|^end|^fin\b|fim|end time|date de fin)/i.test(x)),mi=f(/(dura|minut)/i);
  let un=ki>=0&&/(^|[^k])wh/i.test(H[ki])&&!/kwh/i.test(H[ki])?'wh':'kwh';
  if(un==='kwh'&&ki>=0&&!/kwh/i.test(H[ki])){const v=R.map(r=>schNum(r[ki])).filter(x=>x!=null).sort((a,b)=>a-b);if(v.length&&v[v.length>>1]>300)un='wh'}
  if(sm){ci=sm.d;ki=sm.k;ui=sm.c;un=sm.u}
  return {H,R,d,ci,ki,ui,un,fi,mi}}
function schFill(){const b=$('xschv');if(!b)return;if(!SCH){b.innerHTML='';return}const {H,R,ci,ki,ui,un}=SCH;
  const sel=(id,v,opc)=>`<select id="${id}">${opc?'<option value="-1">— nenhuma —</option>':''}${H.map((x,i)=>`<option value="${i}" ${i===v?'selected':''}>${esc(x||'coluna '+(i+1))}</option>`).join('')}</select>`;
  const rows=schRows(),ok_=rows.filter(r=>r.ok&&!r.dup),nm=ok_.filter(r=>r.mao),dv=ok_.filter(r=>r.dv),okc=rows.filter(r=>r.ok&&r.c!=null),pk=okc.reduce((a,r)=>a+r.k,0),pc=pk?okc.reduce((a,r)=>a+r.c,0)/pk:null;
  b.innerHTML=`<p class="xlgh"><label>Data / início ${sel('xschd',ci)}</label> <label>Energia ${sel('xschk',ki)}</label> <label>em <select id="xschu"><option value="kwh" ${un==='kwh'?'selected':''}>kWh</option><option value="wh" ${un==='wh'?'selected':''}>Wh</option></select></label> <label>Custo ${sel('xschc',ui,1)}</label></p>
<p class="xlgh">🚗 Carro: <b>Kia e-Niro</b> <small>(o carregador de casa é só do Kia)</small> <small>${ui>=0?'Usa o custo do ficheiro.':`Sem custo no ficheiro: uso o preço de casa (${eur(hpOf('kia'),3)}/kWh, menu Custo).`}</small></p>
<div class="xtw"><table><thead><tr><th>Data</th><th>kWh</th><th>Custo</th><th></th></tr></thead><tbody>${rows.filter(r=>r.ok).slice(-8).reverse().map(r=>`<tr><td>${r.d?esc(r.d.replace('T',' ')):'<b class="xmais">?</b>'}</td><td>${r.k==null?'<b class="xmais">?</b>':r.k.toLocaleString('pt-PT',{maximumFractionDigits:2})}</td><td>${r.c==null?'—':eur(r.c)}</td><td><small>${r.dup?'já importado':r.mao?'junta ao teu registo':r.dv?'<b class="xmais">vê se repete</b>':r.ok?'':esc(r.why)}</small></td></tr>`).join('')}</tbody></table></div>
<p><small>${rows.length} linhas no ficheiro · <b>${ok_.length-nm.length} sessões novas</b> · ${nm.length?`<b>${nm.length} que já tinhas escrito à mão</b> · `:''} ${rows.filter(r=>r.ok&&r.dup).length} já importadas · ${rows.filter(r=>!r.ok).length} ignoradas (leituras acumuladas ou inválidas). Em cima, as últimas sessões válidas.</small></p>${nm.length?`<p><small>Os que já tinhas escrito à mão não ficam a dobrar: passam a ter a hora, os kWh e o custo do carregador, e mantêm os km.</small></p>`:''}${dv.length?`<p><b class="xmais">Confirma ${dv.length===1?'este':'estes '+dv.length}:</b> <small>à mesma hora tens um registo teu com kWh muito diferentes. Se for o mesmo carregamento, apaga o teu em 📒 Carregamentos.</small></p><ul>${dv.slice(0,8).map(r=>`<li><small>ficheiro ${esc(r.d.replace('T',' '))}, ${r.k.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh · teu ${esc(r.dv.d.replace('T',' '))}, ${r.dv.kwh.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh</small></li>`).join('')}</ul>`:''}${pc!=null&&Math.abs(pc-hpOf('kia'))>=0.003?`<p class="xlgh">💡 No ficheiro pagas em média <b>${eur(pc,3)}/kWh</b> em casa; o site está a usar ${eur(hpOf('kia'),3)}. <button type="button" id="xschhp" class="cl" data-v="${pc.toFixed(3)}">Usar ${eur(pc,3)}</button></p>`:''}
<p><button type="button" id="xschok" class="go">Importar ${ok_.length} carregamentos</button> <button type="button" id="xschno" class="cl">Cancelar</button></p>`}
function schRows(){const {R,ci,ki,ui,un,fi,mi}=SCH,cap=XV.kia.kwh*1.35;
  const have=new Set(),hk=new Set();S.log.filter(s=>s.casa).forEach(s=>{hk.add(s.d.slice(0,16)+'|'+Math.round(s.kwh*100));if(s.fim)have.add(s.d.slice(0,16)+'|'+s.fim)});
  const L_=R.map(r=>{const dt=schData(r[ci]),de=fi>=0?schData(r[fi]):null;let k=schNum(r[ki]);if(k!=null&&un==='wh')k=k/1000;const c=ui>=0?schNum(r[ui]):null,m=mi>=0?schNum(r[mi]):null;
    const d=dt?loc16(dt):null,fim=de?loc16(de):null;let ok=!!(d&&k&&k>0.05),why='';
    if(ok&&k>cap){ok=false;why='kWh a mais para uma sessão'}
    if(ok&&de){const dm=(de-dt)/6e4;if(dm<=0){ok=false;why='fim antes do início'}else if(m!=null&&Math.abs(dm-m)>2){ok=false;why='leitura acumulada'}else if(dm>4320){ok=false;why='mais de 3 dias'}}
    if(!ok&&!why)why='sem data ou kWh';
    return {d,fim,k,c,ok,why,t0:dt?+dt:0,t1:de?+de:0,dup:!!(d&&((fim&&have.has(d+'|'+fim))||(k&&hk.has(d+'|'+Math.round(k*100)))))}});
  // sessões que se sobrepõem no mesmo carregador: fica a mais curta (a outra é uma leitura acumulada)
  const V=L_.filter(r=>r.ok&&r.t1).sort((a,b)=>a.t0-b.t0);
  for(let i=1;i<V.length;i++){const a=V[i-1],b=V[i];if(b.t0<a.t1&&a.ok&&b.ok){const x=(a.t1-a.t0)>(b.t1-b.t0)?a:b;x.ok=false;x.why='sobreposta a outra sessão'}}
  // os que já estavam escritos à mão (casa, sem hora de fim): juntam-se à sessão mais próxima com energia parecida; os duvidosos ficam assinalados
  const N=L_.filter(r=>r.ok&&!r.dup),pr=[];
  S.log.forEach(s=>{if(!s.casa||s.solar||s.fim||s.src==='sch'||(s.car&&s.car!=='kia'))return;const t=Date.parse(s.d);if(!isFinite(t))return;
    N.forEach(r=>{const a=r.t0,b=r.t1||r.t0,ds=t<a?a-t:t>b?t-b:0,dk=Math.abs(s.kwh-r.k),h=ds/36e5;if(h>12&&s.d.slice(0,10)!==r.d.slice(0,10)&&!(h<=36&&dk<=.15))return;  // hora trocada: aceita até 36 h se os kWh forem iguais
      
      if(dk<=Math.max(1,r.k*.15))pr.push([h+dk*2,s,r]);else if(h<=1)r.dv=s})});
  const us=new Set();pr.sort((x,y)=>x[0]-y[0]).forEach(([,s,r])=>{if(r.mao||us.has(s))return;r.mao=s;us.add(s)});
  N.forEach(r=>{if(r.dv&&(r.mao||us.has(r.dv)))delete r.dv});
  return L_}
document.addEventListener('change',async e=>{const i=e.target;
  if(i.id==='xschf'){const f=i.files[0];i.value='';if(!f)return;SCH=schLer(await f.text());$('xschm').textContent=SCH?`Ficheiro ${f.name}: confirma as colunas e importa.`:'Não consegui ler este ficheiro. Envia-o como CSV.';schFill();return}
  if(!SCH)return;
  if(i.id==='xschd')SCH.ci=+i.value;else if(i.id==='xschk')SCH.ki=+i.value;else if(i.id==='xschc')SCH.ui=+i.value;else if(i.id==='xschu')SCH.un=i.value;else if(i.id==='xschcar'){S.schcar=i.value;sv()}else return;schFill()});
document.addEventListener('click',e=>{if(e.target.id==='xschhp'){S.hpc.kia=+e.target.dataset.v;sv();cfgFill&&cfgFill();CT='';schFill();logFill();toast('Preço de casa atualizado para '+eur(hpOf('kia'),3)+' (Kia)'+'/kWh.');return}if(e.target.id==='xschno'){SCH=null;schFill();$('xschm').textContent='';return}if(e.target.id!=='xschok'||!SCH)return;
  const ck='kia',rows=schRows().filter(r=>r.ok&&!r.dup);
  rows.forEach(r=>{const x={d:r.d,n:'Casa',casa:true,kwh:Math.round(r.k*100)/100,c:Math.round((r.c!=null?r.c:r.k*hpOf(ck))*100)/100,f:'Casa · Schneider',car:ck,src:'sch'};if(r.fim)x.fim=r.fim;if(r.mao){if(r.c==null)x.c=r.mao.c;Object.assign(r.mao,x)}else S.log.push(x)});const jm=rows.filter(r=>r.mao).length;
  S.schm={h:SCH.H.join('|'),d:SCH.ci,k:SCH.ki,c:SCH.ui,u:SCH.un};S.schcar=ck;S.log.sort((a,b)=>a.d<b.d?-1:1);sv();logFill();SCH=null;schFill();
  $('xschm').textContent=`${rows.length-jm} carregamentos em casa importados para o ${CN[ck]}${jm?` e ${jm} ${jm===1?'junto':'juntos'} aos que já tinhas`:''}. Estão em 📒 Carregamentos.`;toast(`${rows.length} carregamentos importados.`)});

// ---- recibos dos postos (PDF da Electroverse, Atlante, EDP, Continente e Moeve): lidos no aparelho, nada é enviado
// REC: {id, d, fim, h (tem hora), kwh, c, op, cod, mor, cp, loc, nota, on, car}; no registo ficam rid (id do recibo) e src 'rec'
const RMES=['jan','fev','mar','abr','mai','jun','jul','ago','set','out','nov','dez'],RMEN=['jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec'];
const recDia=(d,m,y,t)=>`${y}-${String(m).padStart(2,'0')}-${String(d).padStart(2,'0')}T${t||'12:00'}`;
const recMais=(d,min)=>loc16(new Date(Date.parse(d)+min*6e4));
// as horas dos postos Atlante vêm em UTC: nas especificações desde julho de 2026 e nas faturas desde agosto (os emails saem logo a seguir ao fim)
const recUtc=d=>loc16(new Date(d+':00Z'));
const recCod=t=>{const m=String(t||'').match(/PT\*?[A-Z0-9]{3}\*?E?\*?([A-Z]{3})\*(\d{5})/)||String(t||'').match(/\b([A-Z]{3})-(\d{5})\b/);return m?m[1]+'-'+m[2]:''};
const recN=v=>{v=String(v||'').trim();return parseFloat(v.includes(',')?v.replace(/\./g,'').replace(',','.'):v)};
function recLer(L){const t=L.join('\n');let m;
  if(/electroverse/i.test(t)&&/\[kWh\]/i.test(t)){
    const D=[...t.matchAll(/(\d{1,2})(?:st|nd|rd|th|º)?\s+(\p{L}{3})\p{L}*\.?\s+(\d{4})\s+(\d\d:\d\d):\d\d/gu)].map(x=>{const a=x[2].toLowerCase(),k=Math.max(RMES.indexOf(a),RMEN.indexOf(a));return k<0?null:recDia(x[1],k+1,x[3],x[4])}).filter(Boolean);
    const k=t.match(/\[kWh\]\s*€?\s*[\d.,]+\s+([\d.,]+)/i),c=t.match(/(?:Valor a pagar|Amount (?:due|payable|to pay)|Total to pay)\s*€?\s*([\d.,]+)/i),id=t.match(/(?:Recibo|Receipt)(?:\s*(?:nº|no\.?|number|#))?\s+(\d{5,})/i);
    if(!D[0]||!k||!c)return [];
    const mo=t.match(/(?:Endereço|Address)\s+(.+)/i),lo=L.find(x=>/(Fim da sess|Session end|End of session)/i.test(x)),cp=t.match(/\b\d{4}-\d{3}\b/),op=t.match(/(?:Provedor|Provider|Operator)\s+(.+)/i);
    return [{id:'EV-'+(id?id[1]:D[0]),d:D[0],fim:D[1],h:1,kwh:recN(k[1]),c:recN(c[1]),op:op?op[1].trim():'',cod:recCod(t),mor:mo?mo[1].trim():'',cp:cp?cp[0]:'',loc:lo?(lo.match(/\d\d:\d\d:\d\d\s+(\D.*)$/)||['',''])[1].trim():''}]}
  if(/atlante/i.test(t)&&(m=t.match(/(?:Número de recibo:|Refer[êe]ncia d[oa] fatura\s*-)\s*(\d+)/i))){
    const id='ATL-'+m[1],s=t.match(/(\d\d)\/(\d\d)\/(\d{4}) (\d\d:\d\d):\d\d\s*-\s*(\d\d)\/(\d\d)\/(\d{4}) (\d\d:\d\d):\d\d/);
    if(s){const k=t.match(/([\d.,]+)\s*kWh/),c=t.match(/Total \(com IVA\)\s*EUR\s*([\d.,]+)/),ds=t.match(/Green Gems\s*EUR\s*([\d.,]+)/),cd=t.match(/PT[A-Z0-9]{3}-([A-Z]{3}-\d{5})/),d=recDia(s[1],s[2],s[3],s[4]),f=recDia(s[5],s[6],s[7],s[8]),u=/PTATL-/.test(t)&&d>='2026-08';if(!k||!c)return [];
      return [{id,p:2,d:u?recUtc(d):d,fim:u?recUtc(f):f,h:1,kwh:recN(k[1]),c:recN(c[1]),op:'Atlante',cod:cd?cd[1]:'',nota:ds&&recN(ds[1])>0?`Green Gems descontaram ${eur(recN(ds[1]))}`:''}]}
    // especificação: a morada e a duração podem partir de linha, com os preços da coluna ao lado pelo meio
    const j=L.join(' ').replace(/(?:\b\d )?EUR [\d.,]+/g,' ').replace(/(\d{4}-) (\d{3})\b/g,'$1$2').replace(/\s+/g,' '),a=t.match(/(\d\d)\/(\d\d)\/(\d{4}) (\d\d:\d\d):\d\d\s*\|\s*kWh:\s*([\d.,]+)/),c=t.match(/Total \(incl\. impostos\)\s*EUR\s*([\d.,]+)/i);if(!a||!c)return [];
    const du=(j.match(/Dura[çc][ãa]o:(.{0,60})/)||['',''])[1],u=re=>{const x=du.match(re);return x?+x[1]:0},mi=u(/(\d+)\s*hora/)*60+u(/(\d+)\s*minuto/),at=/PT\*ATL\*/.test(t),d0=recDia(a[1],a[2],a[3],a[4]),d=at&&d0>='2026-07'?recUtc(d0):d0,mo=j.match(/:\s*([^:]+?),? (\d{4}(?:-\d{3})?) ([^\d,:]+), PRT/);
    return [{id,p:1,d,fim:mi?recMais(d,mi):undefined,h:1,kwh:recN(a[5]),c:recN(c[1]),op:at?'Atlante':'',cod:recCod(t),mor:mo?mo[1]:'',cp:mo?mo[2]:'',loc:mo?mo[3].trim():'',nota:'preço antes dos Green Gems'}]}
  if(/continente/i.test(t)&&/Carregamento/.test(t)&&(m=t.match(/F[RT]\s*(\d+\/\d+)/))){
    const id='CNT-'+m[1],dt=t.match(/Emiss[ãa]o:\s*(\d{4})\/(\d\d)\/(\d\d)/),R=[...t.matchAll(/Carregamento.*?([\d.,]+)\s*€\s+([\d.,]+)\s+([\d.,]+)\s*€\s+[\d.,]+\s*%\s+([\d.,]+)\s*€/g)];if(!dt||!R.length)return [];
    return [{id,d:recDia(dt[3],dt[2],dt[1]),h:0,kwh:R.reduce((a,x)=>a+recN(x[2]),0),c:R.reduce((a,x)=>a+recN(x[4]),0),op:'Continente'}]}
  if(/moeve/i.test(t)&&(m=t.match(/\bF[SRT] (\S+\/\d+)\s+(\d\d)\/(\d\d)\/(\d{4})/))){
    // só traz a data; o posto vem pelo código MOBI.E
    const k=t.match(/Energ[íi]a[^\n]*?([\d.,]+)\s*kWh/i),c=t.match(/Total a pagar\s*([\d.,]+)\s*€/i),cd=t.match(/\b[A-Z]{3}-\d{5}\b/);if(!k||!c)return [];
    return [{id:'MOE-'+m[1],d:recDia(m[2],m[3],m[4]),h:0,kwh:recN(k[1]),c:recN(c[1]),op:'',cod:cd?cd[0]:''}]}
  if(/EDP Comercial/.test(t)){
    // fatura mensal: uma linha por carregamento, sem IVA; o desconto só sobre a energia reparte-se pelo valor dela
    const R=[...t.matchAll(/(\d\d)\/(\d\d)\/(\d{4}) (\d\d:\d\d):\d\d (\d\d):(\d\d):(\d\d) ([A-Z]{3}-\d{5}) ([\d.,]+) ([\d.,]+) [\d.,]+ [\d.,]+ ([\d.,]+)/g)];
    if(R.length){const v=[...t.matchAll(/Mobilidade el[ée]trica EDP Cart[ãa]o[^\n]*\nFatura[^\n]*?Valor:\s*([\d.,]+)\s*€/g)],tot=v.length?[...new Set(v.map(x=>x[0]))].reduce((a,x)=>a+recN(x.match(/Valor:\s*([\d.,]+)/)[1]),0):null,
        b=R.map(x=>recN(x[11])*1.23+recN(x[9])*.00123),e=R.map(x=>recN(x[10])),sb=b.reduce((a,x)=>a+x,0),se=e.reduce((a,x)=>a+x,0),df=tot!=null&&tot<=sb+.05&&tot>=sb*.4?tot-sb:0;
      return R.map((x,i)=>{const d=recDia(x[1],x[2],x[3],x[4]),mi=+x[5]*60+ +x[6]+ +x[7]/60,mo=t.match(new RegExp('^'+x[8]+' (.+)$','m'));
        return {id:'EDP-'+d,d,fim:recMais(d,mi),h:1,kwh:recN(x[9]),c:Math.max(0,b[i]+(se?df*e[i]/se:0)),op:'',cod:x[8],mor:'',loc:mo?mo[1].split(',').pop().replace(/[\d-]/g,'').trim():'',nota:df<-.05?'desconto da EDP incluído':''}})}
    const dt=t.match(/Data de carregamento\s+(\d\d)\/(\d\d)\/(\d{4})/),k=t.match(/Energia consumida\s+([\d.,]+)\s*kWh/),h=t.match(/in[íi]cio de carregamento\s+(\d\d:\d\d)/),du=t.match(/Dura[çc][ãa]o do carregamento\s+([\d.,]+)\s*min/),l=t.match(/Local de carregamento\s+([A-Z]{3}-\d{5})\S*-(.+?),\s*(\d{4}-\d{3})\s+(.+)/),c=t.match(/Valor Pago[^€]*?([\d.,]+)\s*€\s*(?:\n|$)/);
    if(dt&&k&&h&&c){const d=recDia(dt[1],dt[2],dt[3],h[1]);return [{id:'EDP-'+d,d,fim:du?recMais(d,recN(du[1])):undefined,h:1,kwh:recN(k[1]),c:recN(c[1]),op:'',cod:l?l[1]:'',mor:l?l[2]:'',cp:l?l[3]:'',loc:l?l[4].trim():''}]}}
  return []}
let PDFJ=null;
async function recPdf(buf){if(!PDFJ){PDFJ=await import(new URL('pdfjs/pdf.min.js',location.href.split('#')[0]).href);PDFJ.GlobalWorkerOptions.workerSrc=new URL('pdfjs/pdf.worker.min.js',location.href.split('#')[0]).href}
  const doc=await PDFJ.getDocument({data:new Uint8Array(buf),isEvalSupported:false,verbosity:0}).promise,o=[];
  try{for(let i=1;i<=Math.min(doc.numPages,12);i++){const tc=await(await doc.getPage(i)).getTextContent(),L_=[];
    for(const x of tc.items){if(!x.str||!x.str.trim())continue;const y=x.transform[5];let l=L_.find(l=>Math.abs(l.y-y)<3);if(!l)L_.push(l={y,i:[]});l.i.push([x.transform[4],x.str.trim()])}
    L_.sort((a,b)=>b.y-a.y).forEach(l=>o.push(l.i.sort((a,b)=>a[0]-b[0]).map(x=>x[1]).join(' ').replace(/\s+/g,' ')))}}finally{doc.destroy()}
  return o}
// posto do site a que o recibo se refere: pelo código MOBI.E ou, se não, por código postal, operador e rua
const recNm=v=>String(v||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();
function recPosto(x){if(x.cod){const r=P.find(r=>r[0].startsWith(x.cod));if(r)return r}
  if(!x.cp)return null;const C=P.filter(r=>r[2]===x.cp&&(!x.op||recNm(r[4])===recNm(x.op))),a=recNm(x.mor).replace(/ (\d+|sn|s n)$/,'');
  return C.find(r=>a&&recNm(r[1]).startsWith(a))||(x.op&&C.length===1&&!a?C[0]:null)}
var REC=[];
function recJunta(L){L.forEach(x=>{if(!(x.kwh>0)||!(x.c>=0)||!isFinite(Date.parse(x.d)))return;const o=REC.find(y=>y.id===x.id);
  if(!o){REC.push(x);return}
  // o mesmo carregamento em dois PDF (Atlante): o valor pago vem da fatura, a morada da especificação
  const [a,b]=(x.p||0)>=(o.p||0)?[x,o]:[o,x];for(const k in b)if(k!=='nota'&&(a[k]==null||a[k]===''))a[k]=b[k];if(a!==o)Object.assign(o,a)});REC.sort((a,b)=>a.d<b.d?-1:1)}
// estado de cada recibo face ao registo: dup já importado, mao escrito à mão (junta-se), dv parecido mas com kWh diferentes
// EVA-: carregamento lido da lista da app Electroverse (sem número); o recibo EV- do mesmo dia com os mesmos kWh é o mesmo
const recApp=(a,b)=>/^EVA-/.test(a||'')&&/^EV-/.test(b||'')||/^EV-/.test(a||'')&&/^EVA-/.test(b||'');
function recVer(){const pr=[];REC.forEach(x=>{x.dup=x.mao=x.dv=null;x.po=recPosto(x);x.dup=S.log.find(s=>s.rid===x.id||recApp(s.rid,x.id)&&s.d.slice(0,10)===x.d.slice(0,10)&&Math.abs(s.kwh-x.kwh)<.03)||null});
  S.log.forEach(s=>{if(s.casa||s.rid)return;const t=Date.parse(s.d);REC.forEach(x=>{if(x.dup)return;const a=Date.parse(x.d),b=x.fim?Date.parse(x.fim):a,md=s.d.slice(0,10)===x.d.slice(0,10),h=(t<a?a-t:t>b?t-b:0)/36e5,dk=Math.abs(s.kwh-x.kwh);if(h>12&&!md)return;
    if(dk<=Math.max(.6,x.kwh*.12))pr.push([(x.h?h:0)+dk*2,s,x]);else if(x.h?h<=1:md)x.dv=s})});
  const us=new Set();pr.sort((a,b)=>a[0]-b[0]).forEach(([,s,x])=>{if(x.mao||us.has(s))return;x.mao=s;us.add(s)});REC.forEach(x=>{if(x.mao||us.has(x.dv))x.dv=null})}
const recNome=x=>x.po?x.po[0]:x.op==='Continente'?'Continente Plug&Charge':[x.op,x.cod].filter(Boolean).join(' ')||x.mor||'Posto';
const recOn=x=>x.on==null?!x.dv:x.on,recCar=x=>x.car||(x.mao&&x.mao.car)||S.reccar||'kia';
function recFill(){const b=$('xrecv');if(!b)return;if(!REC.length){b.innerHTML='';return}recVer();
  const N=REC.filter(x=>!x.dup),nd=REC.length-N.length,n=N.filter(recOn).length;
  b.innerHTML=(N.length?`<ul class="xlgu xrec">${N.map(x=>{const i=REC.indexOf(x);return `<li><label class="ck"><input type="checkbox" data-ro="${i}" ${recOn(x)?'checked':''} aria-label="Juntar este carregamento"></label><div><b>${esc(recNome(x))}</b><small>${esc(x.d.slice(8,10)+'/'+x.d.slice(5,7)+'/'+x.d.slice(0,4)+(x.h?' '+x.d.slice(11,16):''))}${x.po||x.loc?' · '+esc(x.po?x.po[3]:x.loc):''}</small>${x.mao?`<small>Junta-se ao que já escreveste (${x.mao.kwh.toLocaleString('pt-PT')} kWh, ${eur(x.mao.c)})</small>`:x.dv?`<small class="xmais">Vê se repete: já tens ${x.dv.kwh.toLocaleString('pt-PT')} kWh ${x.h?'a essa hora':'nesse dia'}</small>`:''}${x.nota?`<small>${esc(x.nota)}</small>`:''}${carSel('xrecc',recCar(x)).replace('<select ',`<select data-rc="${i}" aria-label="Carro" `)}</div><span><b>${eur(x.c)}</b><small>${x.kwh.toLocaleString('pt-PT',{maximumFractionDigits:2})} kWh</small></span></li>`}).join('')}</ul>`:'')+
    (nd?`<p><small>${nd===1?'1 recibo já estava registado.':nd+' recibos já estavam registados.'}</small></p>`:'')+
    `<p>${N.length?`<button type="button" id="xrecok" class="go" ${n?'':'disabled'}>Juntar ${n} ${n===1?'carregamento':'carregamentos'}</button> `:''}<button type="button" id="xrecno" class="cl">${N.length?'Cancelar':'Fechar'}</button></p>`}
function recFim(){REC=[];recFill();if(/^#rec/.test(location.hash))history.replaceState(null,'',location.pathname+location.search)}
function recAbre(){if(window.XMENU)XMENU('xlgp');const b=document.querySelector('.xsub[data-p=xlgp] button[data-t=imp]');if(b)b.click();$('xrecm').textContent='';recFill();setTimeout(()=>{const e=$('xrecb');if(e)e.scrollIntoView({block:'start'})},150)}
async function recFich(F){const m=$('xrecm');m.textContent='A ler…';let ok_=0;const mau=[],img=[];
  for(const f of F){try{const T=await recPdf(await f.arrayBuffer()),L=recLer(T);if(L.length){recJunta(L);ok_++}else if(!T.length)img.push(f.name||'recibo');else mau.push(f.name||'recibo')}catch(e){mau.push(f.name||'recibo')}}
  m.textContent=(ok_?`${ok_} ${ok_===1?'recibo lido':'recibos lidos'}.`:'')+(mau.length?` Não consegui ler: ${mau.join(', ')}. Se for um recibo de carregamento, manda-mo para eu o acrescentar.`:'')+(img.length?` Sem texto para ler (é só imagem): ${img.join(', ')}. Se for da Atlante, usa o outro anexo do email, «Especificação da fatura».`:'');recFill()}
// #rec=<base64url de JSON, simples ou em gzip>: [[id,d,fim,kwh,custo,operador,código,morada,código postal,localidade,nota],...] (d com 10 caracteres = sem hora); #recibo: PDF partilhados com a app
function recLink(h){if(h==='recibo'){recAbre();(async()=>{try{const c=await caches.open('ev-recibos'),K=await c.keys(),F=[];for(const k of K){const r=await c.match(k);if(r)F.push(await r.blob());await c.delete(k)}if(F.length)await recFich(F);else $('xrecm').textContent='O recibo não chegou. Tenta partilhar outra vez ou escolhe o PDF aqui.'}catch(e){$('xrecm').textContent='Não consegui abrir o recibo partilhado. Escolhe o PDF aqui.'}})();return true}
  if(!h.startsWith('rec='))return false;
  (async()=>{try{let B=Uint8Array.from(atob(h.slice(4).replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));if(B[0]===31&&B[1]===139)B=await new Response(new Blob([B]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
    const J=JSON.parse(new TextDecoder().decode(B)),T=v=>v==null?'':String(v).slice(0,120),D=v=>/^\d{4}-\d\d-\d\d(T\d\d:\d\d)?$/.test(v||'');
    REC=[];recJunta(J.filter(a=>Array.isArray(a)&&D(a[1])).map(a=>({id:T(a[0]),d:a[1].length===10?a[1]+'T12:00':a[1],fim:D(a[2])?a[2]:undefined,h:a[1].length>10?1:0,kwh:+a[3],c:+a[4],op:T(a[5]),cod:T(a[6]),mor:T(a[7]),cp:T(a[8]),loc:T(a[9]),nota:T(a[10])})));recAbre()}
  catch(e){toast('Este link de recibos não está completo.')}})();return true}
document.addEventListener('change',async e=>{const i=e.target;if(i.id==='xrecf'){const F=[...i.files];i.value='';if(F.length)await recFich(F);return}
  if(i.dataset&&i.dataset.ro!=null){REC[+i.dataset.ro].on=i.checked;recFill()}else if(i.dataset&&i.dataset.rc!=null){REC.forEach(x=>{if(!x.car)x.car=recCar(x)});REC[+i.dataset.rc].car=i.value;S.reccar=i.value;sv();recFill()}});
document.addEventListener('click',e=>{if(e.target.id==='xrecno'){$('xrecm').textContent='';recFim();return}if(e.target.id!=='xrecok')return;recVer();
  const N=REC.filter(x=>!x.dup&&recOn(x)),jm=N.filter(x=>x.mao).length;
  N.forEach(x=>{const r=x.po,mn=x.fim?(Date.parse(x.fim)-Date.parse(x.d))/6e4:0,kw=mn>0?x.kwh/mn*60:0,dc=r&&conns(r).length&&conns(r).every(isDC)?true:kw>22;
    const y={d:x.d,n:recNome(x),l:r?r[3]:x.loc||'',o:r?r[4]:x.op||'',f:dc?'CCS':'',dc,kwh:Math.round(x.kwh*100)/100,c:Math.round(x.c*100)/100,car:recCar(x),src:'rec',rid:x.id};if(r)y.k=key(r);if(x.fim)y.fim=x.fim;
    const m=x.mao;if(m){['n','l','o','f','k'].forEach(k=>{if(m[k])y[k]=m[k]});if(m.f)y.dc=!!m.dc;if(!x.h)y.d=m.d;Object.assign(m,y)}else S.log.push(y)});
  S.log.sort((a,b)=>a.d<b.d?-1:1);recFim();sv();logFill();
  $('xrecm').textContent=`${N.length===1?'1 carregamento junto':N.length+' carregamentos juntos'} aos Registos${jm?` (${jm} já ${jm===1?'estava escrito':'estavam escritos'} à mão)`:''}.`;toast('Carregamentos dos recibos guardados.')});


// ---- onde carregar o Kia hoje: casa (preço do Kia) contra o posto mais barato perto
function ondeHtml(){const ck='kia',V=XV[ck],a=Math.max(0,Math.min(99,S.sa)),b=Math.max(a+1,Math.min(100,S.sb)),cs=casa(ck,a,b);
  const c0=ME?{lat:ME.lat,lon:ME.lon,t:'de ti'}:S.nb&&S.nb.lat!=null?{lat:S.nb.lat,lon:S.nb.lon,t:'do local dos alertas'}:null;
  const T='Onde carregar o Kia hoje';let h=`<p>🏠 Em casa (${eur(hpOf(ck),3)}/kWh, ${String(Math.min(hkOf(ck),V.ac)).replace('.',',')} kW), de ${a} % a ${b} %: <b>${eur(cs.tot)}</b>, ~${fmin(cs.h)}.</p>`;
  if(!c0)return sec('onde',T,`em casa: ${eur(cs.tot)}`,h+'<p><small>Para comparar com os postos à tua volta, toca em ◎ no mapa (ou guarda um local em Mais › Avisos › Preço baixo perto de mim).</small></p>');
  let best=null;P.forEach(r=>{if(r[16]==='O')return;const d=hav(c0.lat,c0.lon,r[12],r[13]);if(d>15||!uso(r))return;
    connsB(r,ck).forEach(c=>{if(!serve(c,V))return;const x=sim(c,V,a,b,ck);if(x&&(!best||x.tot<best.x.tot))best={r,c,x,d}})});
  if(!best)return sec('onde',T,'em casa',h+`<p><small>Nenhum posto com preço a menos de 15 km ${c0.t}.</small></p>`);
  const df=best.x.tot-cs.tot;
  return sec('onde',T,df>0.05?'em casa':df<-0.05?esc(best.r[0]):'tanto faz',h+`<p>⚡ Posto mais barato a menos de 15 km ${c0.t}: <b>${esc(best.r[0])}</b> (${esc(best.r[3])}, ${fk(best.d)}), ${esc(best.c.f)} ${best.c.kw||''} kW${cdT(best.c)}: <b>${eur(best.x.tot)}</b>, ~${fmin(best.x.h)}.</p><p class="xrp">${df>0.05?`👉 Melhor em casa: poupas ${eur(df)}.`:df<-0.05?`👉 Melhor no posto: poupas ${eur(-df)} (conta com a deslocação).`:'👉 Fica praticamente igual.'}</p>`)}
// ---- horário de vazio: a que horas ligar o Kia em casa (bi-horário, ciclo diário) e quanto poupa
const BH0={v:0.11,f:0.19,i:'22:00',e:'08:00',s0:null,s1:null,ok:false},WF=0.19; // WF: preço fora de vazio posto na app Wiser
S.bh=Object.assign({},BH0,S.bh&&typeof S.bh==='object'?S.bh:{});
const hmin=t=>{const m=/^(\d{1,2}):(\d{2})$/.exec(t||'');return m?(+m[1]%24)*60+ +m[2]:null};
const noVazio=m=>{const i=hmin(S.bh.i),e=hmin(S.bh.e);m=((m%1440)+1440)%1440;return i<=e?m>=i&&m<e:m>=i||m<e};
// custo de uma carga de E kWh em h horas que começa ao minuto m0: cada bocado paga o preço dessa hora
function custoBi(m0,E,h){const T=Math.max(1,Math.round(h*60));let c=0,kf=0;for(let k=0;k<T;k++){const q=E/T;if(noVazio(m0+k))c+=q*S.bh.v;else{c+=q*S.bh.f;kf+=q}}return {c,kf}}
const hTxt=m=>{m=((Math.round(m)%1440)+1440)%1440;return String(Math.floor(m/60)).padStart(2,'0')+':'+String(m%60).padStart(2,'0')};
// o que já carregaste em casa no último ano: que parte caiu fora de vazio, pelo custo de cada sessão da Schneider
function vazPassado(){const d0=new Date(Date.now()-365*864e5).toISOString().slice(0,16),L_=S.log.filter(s=>s.casa&&s.src==='sch'&&ckOf(s)==='kia'&&s.d>=d0&&s.kwh>0&&s.c!=null);
  if(L_.length<10)return null;const p=L_.map(s=>s.c/s.kwh).sort((a,b)=>a-b),v=p[p.length>>1];if(!(v>0&&v<WF-0.02))return null;
  let k=0,kf=0;L_.forEach(s=>{k+=s.kwh;kf+=s.kwh*Math.max(0,Math.min(1,(s.c/s.kwh-v)/(WF-v)))});
  return {n:L_.length,k,kf,pv:1-kf/k,x:kf*Math.max(0,S.bh.f-S.bh.v)}}
function vazCalc(agora){const B=S.bh,V=XV.kia,a=Math.max(0,Math.min(99,B.s0!=null?B.s0:S.sa)),b=Math.max(a+1,Math.min(100,B.s1!=null?B.s1:S.sb)),{E,h}=carga('kia',false,hkOf('kia'),a,b),ini=hmin(B.i);
  const ja=custoBi(agora,E,h),vz=custoBi(ini,E,h),dentro=noVazio(agora),df=ja.c-vz.c;
  return {a,b,E,h,ini,ja,vz,dentro,df,espera:df>0.05}}
function vazCorpo(){const B=S.bh,n=new Date(),ag=n.getHours()*60+n.getMinutes(),r=vazCalc(ag),kw=String(Math.min(hkOf('kia'),XV.kia.ac)).replace('.',',');
  const m0=r.espera?r.ini:ag,c=r.espera?r.vz:r.ja,u=vazPassado(),muda=n>=new Date(2027,6,1)&&B.i==='22:00'&&B.e==='08:00';
  const N=(id,t,v,at)=>`<label>${t} <input id="${id}" value="${v}" ${at}></label>`,num='type="number" inputmode="decimal"';
  let h=`<p class="xrp">👉 ${r.espera?`Começa a carregar às <b>${B.i}</b>: poupas <b>${eur(r.df)}</b> em vez de ligar já.`:r.dentro?`Podes ligar <b>já</b>: é vazio até às ${B.e}.`:'Tanto faz ligar já ou esperar.'}</p>`;
  h+=`<ul class="xval"><li><span>De ${r.a} % a ${r.b} % (${kw} kW)</span><b>${r.E.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh · ${fmin(r.h)}</b></li><li><span>Pronto às</span><b>${hTxt(m0+r.h*60)}</b></li><li><span>Custo</span><b>${eur(c.c)}</b></li>${r.espera?`<li><span>Se ligares já</span><b>${eur(r.ja.c)}</b></li>`:''}</ul>`;
  if(c.kf>0.5&&r.espera)h+=`<p><small>Não cabe tudo no vazio: ${c.kf.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh ficam ao preço mais caro.</small></p>`;
  h+=`<div class="xvzf">${N('xvz0','Bateria agora (%)',r.a,num+' min="0" max="99"')}${N('xvz1','Carregar até (%)',r.b,num+' min="1" max="100"')}</div>`;
  if(u)h+=`<p>No último ano, <b>${Math.round(u.pv*100)} %</b> do que carregaste em casa já foi no vazio. O resto custou-te a mais cerca de <b>${eur(u.x)}</b>.</p>`;
  if(muda)h+='<p>⚠️ O vazio está a mudar para 22:30–08:30 durante o 2.º semestre de 2027. Quando a tua empresa de luz te avisar, muda as horas em baixo.</p>';
  h+=`<details class="xaj" ${VZA?'open':''}><summary>Preços e horas ${B.ok?'':'(preços por confirmar)'}</summary><div class="xvzf">${N('xvzv','Vazio (€/kWh)',B.v,num+' min="0" max="2" step="0.0001"')}${N('xvzp','Fora de vazio (€/kWh)',B.f,num+' min="0" max="2" step="0.0001"')}${N('xvzi','Vazio começa',B.i,'type="time"')}${N('xvze','Vazio acaba',B.e,'type="time"')}</div><small>${B.ok?'':'Os preços são os que a app da Schneider usa, não os da tua fatura. Confirma-os e muda-os aqui. '}Tarifa bi-horária diária: igual todos os dias, fins de semana incluídos. Para não teres de esperar acordado, programa a hora de início na app Wiser Home ou no carro.</small></details>`;
  return {h,t:r.espera?`às ${B.i} · poupas ${eur(r.df)}`:r.dentro?'podes ligar já':'tanto faz'}}
let VZA=false;
function vazHtml(){if(!S.log.some(s=>s.casa&&ckOf(s)==='kia'))return '';const r=vazCorpo();return sec('vaz','A que horas ligar o Kia',r.t,`<div id="xvz">${r.h}</div>`)}
function vazFill(){const el=$('xvz');if(!el)return;const r=vazCorpo();el.innerHTML=r.h;const em=el.closest('details.xsec').querySelector('summary em');if(em)em.textContent=r.t}
document.addEventListener('toggle',e=>{const d=e.target;if(d.dataset&&d.dataset.sk==='vaz'&&d.open)vazFill();else if(d.closest&&d.closest('#xvz'))VZA=d.open},true);
document.addEventListener('change',e=>{const id=e.target.id;if(!/^xvz[01vpie]$/.test(id))return;const B=S.bh,x=parseFloat(String(e.target.value).replace(',','.'));
  if(id==='xvzi'||id==='xvze'){if(hmin(e.target.value)!=null)B[id==='xvzi'?'i':'e']=e.target.value}
  else if(!isNaN(x)){if(id==='xvz0')B.s0=Math.max(0,Math.min(99,Math.round(x)));else if(id==='xvz1')B.s1=Math.max(1,Math.min(100,Math.round(x)));else{B[id==='xvzv'?'v':'f']=Math.max(0,Math.min(2,x));B.ok=true}}
  sv();vazFill()});
// ---- solar do Ford: estimativa por mês (produção típica em Portugal por kWp) e o que já registaste
const SOLF=[65,85,120,140,160,170,180,170,135,105,70,60]; // kWh por kWp em cada mês (centro do país, aproximado)
if(!S.sol||typeof S.sol!=='object')S.sol={kwp:3,pct:40};
function solHtml(){const ck='ford',hp=hpOf(ck),now=new Date(),reg=new Map();S.log.filter(s=>s.solar&&ckOf(s)===ck).forEach(s=>{const m=s.d.slice(0,7);reg.set(m,(reg.get(m)||0)+s.kwh)});
  let h=`<p class="xlgh"><label>Painéis <input type="number" id="xsolk" min="0" max="30" step="0.1" inputmode="decimal" value="${S.sol.kwp}"> kWp</label> <label>Parte que vai para o carro <input type="number" id="xsolp" min="0" max="100" step="5" inputmode="numeric" value="${S.sol.pct}"> %</label></p>`;
  h+='<div class="xtw"><table><thead><tr><th>Mês</th><th>Estimativa para o carro</th><th>Poupança estimada</th><th>Registado</th></tr></thead><tbody>';
  for(let k=-2;k<4;k++){const d=new Date(now.getFullYear(),now.getMonth()+k,1),m=d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0'),e=S.sol.kwp*SOLF[d.getMonth()]*S.sol.pct/100,r=reg.get(m);
    h+=`<tr${k===0?' style="font-weight:700"':''}><td>${d.toLocaleDateString('pt-PT',{month:'short',year:'numeric'})}</td><td>${Math.round(e)} kWh</td><td>${eur(e*hp)}</td><td>${r?Math.round(r)+' kWh ('+eur(r*hp)+')':k>0?'':'—'}</td></tr>`}
  {const a=S.sol.kwp*SOLF[now.getMonth()]*S.sol.pct/100;return sec('sol','Solar do Ford',`~${Math.round(a)} kWh este mês`,h+`</tbody></table></div><p><small>Estimativa com a produção típica em Portugal (cerca de 1 450 kWh por kWp num ano) e o preço de casa do Ford (${eur(hp,3)}/kWh). O registado são os carregamentos marcados ☀️ Solar.</small></p>`)}}

document.addEventListener('change',e=>{const i=e.target;if(!i.classList||!i.classList.contains('xkmi'))return;const v=nf(i.value),ck=i.dataset.c,m=i.dataset.m;S.kmm[ck]=S.kmm[ck]||{};if(v>0)S.kmm[ck][m]=v;else delete S.kmm[ck][m];sv();logFill()});
// ---- km por mês, por carro
function kmmHtml(){const mm=new Date().toISOString().slice(0,7),ls=[];Object.entries(S.kmm).forEach(([ck,m])=>Object.entries(m).forEach(([k,v])=>ls.push([k,ck,v])));ls.sort((a,b)=>a[0]<b[0]?1:-1);
  return `<p class="xlgh">📏 Km do mês: <input type="month" id="xkmm" value="${mm}"> ${carSel('xkmc',S.car||'kia').replace('<select ','<select id="xkmc" ')} <input type="number" id="xkmv" min="0" step="1" inputmode="numeric" placeholder="km" style="width:6em"> <button type="button" id="xkms" class="cl">Guardar</button></p>`+
  (ls.length?'<p><small>'+ls.slice(0,12).map(([m,ck,v])=>`${m.slice(5)}/${m.slice(0,4)} ${CN[ck]||ck}: ${v.toLocaleString('pt-PT')} km <button type="button" class="xkmd" data-c="${ck}" data-m="${m}" aria-label="Apagar">✕</button>`).join(' · ')+'</small></p>':'')}
document.addEventListener('click',e=>{if(e.target.id==='xkms'){const m=$('xkmm').value,ck=$('xkmc').value,v=nf($('xkmv').value);if(!m||!(v>0)){toast('Escreve o mês e os km.');return}(S.kmm[ck]=S.kmm[ck]||{})[m]=v;sv();logFill();toast(`Guardado: ${v} km em ${m.slice(5)}/${m.slice(0,4)} (${CN[ck]}).`);return}
  const d=e.target.closest('.xkmd');if(d&&S.kmm[d.dataset.c]){delete S.kmm[d.dataset.c][d.dataset.m];sv();logFill()}});

// ---- simulador "e se": custo de um ano por carro em cada cenário (a partir dos últimos 12 meses registados)
function esHtml(){const d0=new Date(Date.now()-365*864e5).toISOString().slice(0,16),L_=S.log.filter(s=>s.d>=d0&&XV[s.car]);if(!L_.length)return '';
  const first=L_.reduce((a,s)=>s.d<a?s.d:a,L_[0].d),dias=Math.max(30,(Date.now()-Date.parse(first))/864e5),fa=365/dias;
  const fo=S.log.filter(s=>!s.casa),kf=fo.reduce((a,s)=>a+s.kwh,0),pfo=kf?fo.reduce((a,s)=>a+s.c,0)/kf:null;
  let h=`<p><small>Custo de um ano, ao ritmo dos registos${fa>1.05?` (${Math.round(dias)} dias, multiplicado para um ano)`:''}.</small></p><div class="xtw"><table><thead><tr><th>Carro</th><th>Como está</th><th>Só em casa</th><th>Só fora${pfo!=null?` <small>(${eur(pfo,3)}/kWh)</small>`:''}</th><th>Mais solar</th></tr></thead><tbody>`;
  ['kia','ford','out'].forEach(ck=>{const C=L_.filter(s=>s.car===ck);if(!C.length)return;const hp=hpOf(ck),lh=lossP(ck,false,hkOf(ck));
    const at=C.reduce((a,s)=>a+s.c,0)*fa,B=C.reduce((a,s)=>a+bat(s),0)*fa,W=C.reduce((a,s)=>a+s.kwh,0)*fa,so=C.filter(s=>s.solar).reduce((a,s)=>a+s.kwh,0)*fa;
    const ca=Math.max(0,B*(1+lh)-so)*hp,fr=pfo!=null?W*pfo:null;
    let ms='—';if(ck==='ford'){const est=S.sol.kwp*1450*S.sol.pct/100,rest=Math.max(0,W-so),pm=rest?at/rest:0,x=Math.max(0,Math.min(est-so,rest)),c2=at-x*pm;ms=`${eur(c2)}<br><small>com ${String(S.sol.kwp).replace('.',',')} kWp a ${S.sol.pct} % (+${Math.round(Math.max(0,est-so))} kWh/ano)</small>`}
    const df=v=>v==null?'—':`${eur(v)}<br><small class="${v<=at?'xmenos':'xmais'}">${v<=at?'−':'+'}${eur(Math.abs(v-at))}</small>`;
    h+=`<tr><td><b>${esc(CN[ck])}</b><br><small>${Math.round(W)} kWh/ano</small></td><td><b>${eur(at)}</b></td><td>${df(ca)}</td><td>${df(fr)}</td><td>${ms}</td></tr>`});
  return sec('ese','E se carregasse só em casa?','',h+'</tbody></table></div><p><small>«Só em casa» usa o preço e as perdas de casa de cada carro (o solar continua a 0 €). «Só fora» usa o que pagaste em média nos postos. «Mais solar» troca energia paga pela solar a mais, ao preço médio que pagas hoje, e muda com os kWp e a percentagem do Solar do Ford.</small></p>')}
// ---- resumo do ano, para partilhar
function anoDados(){const y=String(new Date().getFullYear()),L_=S.log.filter(s=>s.d.slice(0,4)===y);if(!L_.length)return null;const F=S.fuel,FC={g:2.31,d:2.68}[F.t]||2.31;
  let km=0,kmr=0,lit=0,fu=0,fal=0,faB=0;['kia','ford','out'].forEach(ck=>{const m=kmMes(ck),E={};L_.forEach(s=>{if(ckOf(s)===ck){const k=s.d.slice(0,7);E[k]=(E[k]||0)+bat(s)}});Object.entries(m).forEach(([k,x])=>{if(k.slice(0,4)===y){const f=falta(ck,k);if(f){fal+=f.e;faB+=f.b}km+=x.km;kmr+=x.km;const l=x.km*flOf(ck)/100;lit+=l;fu+=l*fpM(k)}});Object.keys(E).forEach(k=>{if(!m[k]){const q=E[k]/consUse(ck)*100;const l=q*flOf(ck)/100;km+=q;lit+=l;fu+=l*fpM(k)}})});
  const kwh=L_.reduce((a,s)=>a+s.kwh,0),pg=L_.reduce((a,s)=>a+s.c,0),fo=L_.filter(s=>!s.casa),pf=fo.reduce((a,s)=>a+emCasa(s)-s.c,0),co2=Math.max(0,lit*FC-(kwh+faB)*0.1);
  const cnt=new Map();fo.forEach(s=>cnt.set(s.n,(cnt.get(s.n)||0)+1));const fav=[...cnt].sort((a,b)=>b[1]-a[1])[0];
  const so=L_.filter(s=>s.solar).reduce((a,s)=>a+s.kwh,0);
  return {y,km,kmr,kwh,fal,pt:pg+fal,pg,pf,fu,co2,fav,so,n:L_.length,nf:fo.length}}
function anoHtml(){const a=anoDados();if(!a)return '';const k=v=>Math.round(v).toLocaleString('pt-PT');
  return sec('ano',`O meu ${a.y}`,`${a.fu>=a.pt?'poupei '+(a.fal?'~':'')+eur(a.fu-a.pt):eur(a.pg)}`,`<div class="xano"><p>🚗 ${a.kmr?'':'~'}${k(a.km)} km · ⚡ ${k(a.kwh)} kWh em ${a.n} carregamentos${a.so?` (☀️ ${k(a.so)} kWh solares)`:''}</p><p>💶 Paguei ${eur(a.pg)} · em ${FN[S.fuel.t]} seriam ${eur(a.fu)} → <b class="xmenos">poupei ${eur(a.fu-a.pt)}</b></p><p>${a.fal?`<small>Faltam carregamentos: descontei ~${eur(a.fal)} de energia estimada.</small><br>`:''}🌱 ~${k(a.co2)} kg de CO₂ evitados${a.fav?` · ⭐ Posto preferido: ${esc(a.fav[0])} (${a.fav[1]}×)`:''}</p></div><button type="button" id="xanos" class="cl">📤 Partilhar o meu ${a.y}</button>`)}
document.addEventListener('click',e=>{const b=e.target.closest('#xanos');if(!b)return;const a=anoDados();if(!a)return;b.parentNode.querySelectorAll('.xshw,.xsht').forEach(x=>x.remove());const k=v=>Math.round(v).toLocaleString('pt-PT');
  partilhar('O meu '+a.y,`🎉 O meu ${a.y} em elétrico\n🚗 ${a.kmr?'':'~'}${k(a.km)} km\n⚡ ${k(a.kwh)} kWh em ${a.n} carregamentos${a.so?`\n☀️ ${k(a.so)} kWh do sol`:''}\n💶 Paguei ${eur(a.pg)} (em ${FN[S.fuel.t]} seriam ${eur(a.fu)}): poupei ${eur(a.fu-a.pt)}\n🌱 ~${k(a.co2)} kg de CO₂ evitados${a.fav?`\n⭐ Posto preferido: ${a.fav[0]}`:''}\nPoupar como um Xixaro: ${base()}`,b)});

// ---- avisar quando um posto ficar livre (com a página aberta: consulta o estado ao vivo a cada minuto, até 2 horas)
const WAT=new Map();
function bip(){try{const c=new (window.AudioContext||window.webkitAudioContext)();[0,0.25,0.5].forEach(t=>{const o=c.createOscillator(),g=c.createGain();o.frequency.value=880;o.connect(g);g.connect(c.destination);g.gain.value=0.15;o.start(c.currentTime+t);o.stop(c.currentTime+t+0.15)})}catch(_){}try{navigator.vibrate&&navigator.vibrate([200,100,200])}catch(_){}}
function watBtn(k){document.querySelectorAll('.xwat').forEach(b=>{if(b.dataset.k===k)b.textContent=WAT.has(k)?'🔔 À espera que fique livre… (tocar para parar)':'🔔 Avisar quando ficar livre'})}
async function watTick(k){const w=WAT.get(k),r=w&&w.r||KM.get(k);if(!w||!r)return;if(Date.now()-w.t0>2*36e5){WAT.delete(k);watBtn(k);toast('Deixei de vigiar '+r[0]+' (2 horas).');return}
  try{const j=await fetch('/estado?p='+r[12]+','+r[13]).then(x=>x.ok?x.json():[]);const e=j&&j[0]&&j[0].evses||{};
    if((e.AVAILABLE||0)>0){WAT.delete(k);watBtn(k);const t=`✅ ${r[0]} tem ${e.AVAILABLE} ${e.AVAILABLE===1?'ponto livre':'pontos livres'} agora.`;toast(t);bip();
      try{if(window.Notification&&Notification.permission==='granted'){const n=new Notification('Posto livre',{body:t,tag:'xlivre'});n.onclick=()=>{focus();n.close()}}}catch(_){}return}}catch(_){}
  w.h=setTimeout(()=>watTick(k),60000)}
document.addEventListener('click',e=>{const b=e.target.closest('.xwat');if(!b)return;const k=b.dataset.k,r=rDe(b,k);if(!r)return;
  if(WAT.has(k)){clearTimeout(WAT.get(k).h);WAT.delete(k);watBtn(k);return}
  if(location.protocol!=='https:'){toast('O estado ao vivo só funciona no site publicado.');return}
  try{if(window.Notification&&Notification.permission==='default')Notification.requestPermission()}catch(_){}
  WAT.set(k,{t0:Date.now(),r});watBtn(k);toast('Vou ver a cada minuto se '+r[0]+' fica livre (mantém esta página aberta). Para avisos com o site fechado, marca «Quando ficar livre» nos ⭐ Alertas.');watTick(k)});
// ---- tempo no planeador: frio e vento aumentam o consumo (Open-Meteo, sem chave)
function wxPts(){const o=[];RT.lay.eachLayer(l=>{if(l.options&&(l.options.title==='Origem'||l.options.title==='Destino')&&l.getLatLng)o.push(l.getLatLng())});return o}
function wxFator(t,v){const ft=Math.min(0.35,Math.max(0,15-t)*0.015),fv=Math.min(0.1,Math.max(0,v-15)*0.003);return {ft,fv,f:1+ft+fv}}
async function wxAjusta(){const box=$('xwxm'),pts=wxPts(),ck=$('rcar').value;if(!CAR[ck]){box.textContent='Escolhe um carro na rota.';return}
  if(pts.length<2){box.textContent='Traça a rota primeiro.';return}
  const P_=[pts[0],L.latLng((pts[0].lat+pts[1].lat)/2,(pts[0].lng+pts[1].lng)/2),pts[1]];box.textContent='A ver o tempo na rota…';
  try{const u='https://api.open-meteo.com/v1/forecast?latitude='+P_.map(p=>p.lat.toFixed(3)).join(',')+'&longitude='+P_.map(p=>p.lng.toFixed(3)).join(',')+'&current=temperature_2m,wind_speed_10m,precipitation&wind_speed_unit=kmh&timezone=auto';
    let j=await fetch(u).then(x=>x.json());if(!Array.isArray(j))j=[j];
    const T=j.map(x=>x.current.temperature_2m),V=j.map(x=>x.current.wind_speed_10m),R=j.map(x=>x.current.precipitation||0);
    const t=T.reduce((a,b)=>a+b,0)/T.length,v=V.reduce((a,b)=>a+b,0)/V.length,ch=Math.max(...R)>0.2,x=wxFator(t,v),f=x.f+(ch?0.05:0);
    const base=S.cons[ck]||CAR[ck].cs,nv=Math.round(base*f*10)/10;S.wxb={ck,base};$('rcs').value=nv;
    box.innerHTML=`🌡️ ${Math.round(t)} °C, 💨 ${Math.round(v)} km/h${ch?', 🌧️ chuva':''} na rota → consumo <b>+${Math.round((f-1)*100)} %</b> (${String(base).replace('.',',')} → ${String(nv).replace('.',',')} kWh/100 km). <button type="button" id="xwxr" class="cl">Repor</button>`;
    rota()}catch(_){box.textContent='Não consegui obter o tempo agora. Tenta outra vez.'}}
document.addEventListener('click',e=>{if(e.target.id==='xwxb'){wxAjusta();return}if(e.target.id==='xwxr'&&S.wxb){$('rcs').value=S.wxb.base;$('xwxm').textContent='Consumo reposto.';rota()}});

if(!S.dia||typeof S.dia!=='object')S.dia={on:false,r:15};
function diaFill(){if(!$('xdiao'))return;$('xdiao').checked=!!S.dia.on;$('xdiar').value=S.dia.r}
document.addEventListener('change',e=>{const i=e.target;if(i.id==='xdiao'){S.dia.on=i.checked;if(i.checked&&(!S.nb||S.nb.lat==null))toast('Falta o local: toca em 📍 Usar a minha localização.');sv()}else if(i.id==='xdiar'){const v=nf(i.value);if(v>0){S.dia.r=Math.min(100,v);sv()}}});

// ---- datas dos carros: seguro, IUC e inspeção (com custo)
if(!S.dt||typeof S.dt!=='object')S.dt={};
const DTN={seg:'🛡️ Seguro',iuc:'🧾 IUC',ipo:'🔧 Inspeção'};
// a data repete-se todos os anos: passados 30 dias, conta a do ano seguinte
function dtProx(d){const x=new Date(d+'T12:00'),h=Date.now()-31*864e5;while(x.getTime()<h)x.setFullYear(x.getFullYear()+1);return loc16(x).slice(0,10)}
function dtFill(){const b=$('xdtl');if(!b)return;const hoje=new Date(new Date().toDateString());
  b.innerHTML=[ckC()].map(ck=>{const D=S.dt[ck]||{};let tot=0;
    const rows=Object.keys(DTN).map(k=>{const x=D[k]||{},px=x.d&&x.d>'2000'?dtProx(x.d):null,dd=px?Math.round((new Date(px+'T00:00')-hoje)/864e5):null,dt_=px&&px!==x.d?`<small>${new Date(px+'T12:00').toLocaleDateString('pt-PT')}</small> · `:'';if(typeof x.c==='number')tot+=x.c;
      const est=dd==null?'':dd<0?`<b class="xmais">passou há ${-dd} ${dd===-1?'dia':'dias'}</b> <button type="button" class="cl xdt1" data-c="${ck}" data-k="${k}">+1 ano</button>`:dd<=30?`<b class="xmais">faltam ${dd} ${dd===1?'dia':'dias'}</b>`:`<small>faltam ${dd} dias</small>`;
      return `<tr><td>${DTN[k]}</td><td><input type="date" class="xdtd" data-c="${ck}" data-k="${k}" value="${x.d||''}"></td><td><input type="number" class="xdtc" data-c="${ck}" data-k="${k}" min="0" step="1" inputmode="decimal" value="${x.c??''}" placeholder="€ por ano" aria-label="Custo por ano"></td><td>${dt_}${est}</td></tr>`}).join('');
    return `<p><b>${esc(XV[ck].n.replace(/ \(.*/,''))}</b>${tot?` <small>· ${eur(tot)} por ano</small>`:''}</p><div class="xtw"><table><tbody>${rows}</tbody></table></div>`}).join('');
  {const D=S.dt[ckC()]||{},L=Object.keys(DTN).filter(k=>D[k]&&D[k].d>'2000').map(k=>[DTN[k].replace(/^\S+ /,''),Math.round((new Date(dtProx(D[k].d)+'T00:00')-hoje)/864e5)]).sort((a,b)=>a[1]-b[1])[0];
    secv('dt',L?`<span class="${L[1]<=30?'xmais':''}">${L[0]} ${L[1]===0?'hoje':L[1]<0?'passou':'em '+L[1]+(L[1]===1?' dia':' dias')}</span>`:'por preencher')}}
document.addEventListener('change',e=>{const i=e.target;if(!i.classList||!(i.classList.contains('xdtd')||i.classList.contains('xdtc')))return;const ck=i.dataset.c,k=i.dataset.k;S.dt[ck]=S.dt[ck]||{};const x=S.dt[ck][k]=S.dt[ck][k]||{};
  if(i.classList.contains('xdtd'))x.d=i.value||undefined;else{const v=nf(i.value);x.c=v==null?undefined:v}sv();setTimeout(()=>{const f=document.activeElement,c=f&&f.classList&&['xdtd','xdtc'].find(q=>f.classList.contains(q)),q=c&&f.dataset.k;carFill();const n=c&&document.querySelector(`.${c}[data-k="${q}"]`);if(n)n.focus()},0)});
document.addEventListener('click',e=>{const b=e.target.closest('.xdt1');if(!b)return;const x=(S.dt[b.dataset.c]||{})[b.dataset.k];if(!x||!x.d)return;const d=new Date(x.d+'T12:00');d.setFullYear(d.getFullYear()+1);x.d=d.toISOString().slice(0,10);sv();dtFill()});

// ---- painel 🚗 O meu carro: manutenção, faturas, custo total, poupança acumulada, Excel
if(!S.mt||typeof S.mt!=='object')S.mt={};if(!Array.isArray(S.mf))S.mf=[];if(!S.desde||typeof S.desde!=='object')S.desde={};if(!S.lmax||typeof S.lmax!=='object')S.lmax={on:true,v:0.35};
const MTD={pr:30,rot:10000,revd:365,revk:30000};
const hojeD=()=>hojeL().slice(0,10),diasDe=d=>Math.round((new Date(hojeD()+'T00:00')-new Date(d+'T00:00'))/864e5);
const ckC=()=>XV[($('xcck')||{}).value]?$('xcck').value:'kia';
const mtOf=ck=>S.mt[ck]=S.mt[ck]||{};
function odoOf(ck){const m=mtOf(ck);let o=m.odo||0;S.log.forEach(s=>{if(s.car===ck&&s.km>o)o=s.km});S.mf.forEach(x=>{if(x.car===ck&&x.km>o)o=x.km});return o||null}
const segAno=ck=>{const x=S.dt&&S.dt[ck]&&S.dt[ck].seg;return x&&typeof x.c==='number'?x.c:0};
const fixoAno=ck=>{const D=S.dt&&S.dt[ck]||{};return ['seg','iuc','ipo'].reduce((a,k)=>a+(D[k]&&typeof D[k].c==='number'?D[k].c:0),0)};
// custo por mês de um carro: energia (registos), fixos (seguro+IUC+inspeção a dividir por 12), manutenção (faturas do mês)
// quadro com os 12 meses, para escrever os km todos de uma vez
let KGY=null;
function kgHtml(ck){const a=new Date().getFullYear(),y=KGY||a,h=hojeD().slice(0,7),K=kmMes(ck),T=S.kmm[ck]||{};let tot=0,q=0;
  const cel=Array.from({length:12},(_,i)=>{const m=y+'-'+String(i+1).padStart(2,'0'),x=K[m];if(x){tot+=x.km;q++}
    return `<label>${new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'short'}).replace('.','')} <input type="number" class="xkg" data-c="${ck}" data-m="${m}" min="0" step="1" inputmode="numeric" value="${T[m]>0?T[m]:''}" placeholder="${x?x.km:''}" ${m>h?'disabled':''}></label>`}).join('');
  return `<p><button type="button" class="cl" data-kgy="${y-1}" aria-label="Ano anterior">◀</button> <b>${y}</b> <button type="button" class="cl" data-kgy="${y+1}" aria-label="Ano seguinte" ${y>=a?'disabled':''}>▶</button>${q?` <small>· ${kmF(tot)} km em ${q} ${q===1?'mês':'meses'}</small>`:''}</p><div class="xkgg">${cel}</div><p><small>Ficam logo guardados. A cinzento: km lidos dos teus carregamentos.</small></p>`}
document.addEventListener('change',e=>{const i=e.target;if(!i.classList||!i.classList.contains('xkg'))return;const v=nf(i.value),ck=i.dataset.c,m=i.dataset.m;S.kmm[ck]=S.kmm[ck]||{};if(v>0)S.kmm[ck][m]=Math.round(v);else delete S.kmm[ck][m];sv();
  setTimeout(()=>{const f=document.activeElement,q=f&&f.classList&&f.classList.contains('xkg')?f.dataset.m:null;logFill();const n=q&&document.querySelector(`.xkg[data-m="${q}"]`);if(n){n.focus();n.select()}},0)});
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('button[data-kgy]');if(b){KGY=+b.dataset.kgy;$('xkgl').innerHTML=kgHtml(ckC())}});
// compra: S.aq[carro] = {t:'c' pronto | 'k' crédito, v preço, e entrada, p prestação, i 1.º mês, n n.º de prestações, f valor final}
if(!S.aq||typeof S.aq!=='object')S.aq={};
const mAdd=(m,k)=>{const d=new Date(+m.slice(0,4),+m.slice(5,7)-1+k,1);return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')};
const mDif=(a,b)=>(+b.slice(0,4)-+a.slice(0,4))*12+(+b.slice(5,7)-+a.slice(5,7));
function credito(ck){const A=S.aq[ck]||{};if(A.t!=='k'||!(A.p>0)||!A.i||!(A.n>0))return null;const n=Math.round(A.n),pg=Math.max(0,Math.min(n,mDif(A.i,hojeD().slice(0,7))+1)),e=A.e||0,f=A.f||0,fim=mAdd(A.i,n-1);
  return {i:A.i,n,pg,p:A.p,e,f,fim,acabou:pg>=n,pago:e+pg*A.p,falta:(n-pg)*A.p+(pg>=n?0:f),tot:e+n*A.p+f}}
function custoMeses(ck){const M={};const g=m=>M[m]=M[m]||{e:0,kwh:0,b:0,mf:0,km:0,kr:false,cr:0};const K=credito(ck);
  if(K)for(let j=0;j<K.pg;j++)g(mAdd(K.i,j)).cr=K.p;
  S.log.forEach(s=>{if(s.car!==ck)return;const o=g(s.d.slice(0,7));o.e+=s.c;o.kwh+=s.kwh;o.b+=bat(s)});
  S.mf.forEach(x=>{if(x.car===ck&&x.d)g(x.d.slice(0,7)).mf+=x.c||0});
  Object.entries(kmMes(ck)).forEach(([m,x])=>{const o=g(m);o.km=x.km;o.kr=true});
  const D=S.desde[ck]||{},h=hojeD().slice(0,7),fx=fixoAno(ck)/12,sg=segAno(ck)/12;
  if(fx>0&&D.m&&D.m<=h)for(let j=mDif(D.m,h);j>=0;j--)g(mAdd(D.m,j));  // os fixos contam em todos os meses desde a compra
  Object.entries(M).forEach(([m,o])=>{o.er=o.e;const f=falta(ck,m);if(f){o.ef=f.e;o.e+=f.e}if(!o.kr&&o.b)o.km=o.b/consUse(ck)*100;o.fx=fx;o.sg=sg;o.t=o.e+o.fx+o.mf+o.cr});return M}
function aqHtml(ck){const A=S.aq[ck]||{},T=A.t||'',D=S.desde[ck]||{},K=credito(ck);
  const num=(k,l,ph,st)=>`<label>${l} <input type="number" class="xaq" data-k="${k}" min="0" step="${st||'0.01'}" inputmode="decimal" value="${A[k]??''}" placeholder="${ph}"></label> `;
  let h=`<p><label>Comprei <select class="xaq" data-k="t"><option value="">(não contar)</option><option value="c" ${T==='c'?'selected':''}>a pronto</option><option value="k" ${T==='k'?'selected':''}>com crédito ou leasing</option></select></label> `;
  if(T==='c')h+=num('v','Custo inicial','€')+'</p>';
  else if(T==='k')h+=num('e','Entrada','€')+num('p','Prestação por mês','€')+`<label>1.ª prestação <input type="month" class="xaq" data-k="i" value="${A.i||''}"></label> `+num('n','Número de prestações','meses','1')+num('f','Valor final','€, se houver')+'</p>';
  else h+='</p>';
  const mes=m=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'long',year:'numeric'});
  if(T==='c'&&A.v>0){const n=D.m?Math.max(1,mDif(D.m,hojeD().slice(0,7))+1):null;h+=`<div class="xano"><p>💶 Custo inicial: <b>${eur(A.v)}</b>${n?` · dá ${eur(A.v/n)} por mês nos ${n} ${n===1?'mês':'meses'} que já tens o carro`:' <small>(escreve em cima desde quando tens o carro para veres o valor por mês)</small>'}</p></div>`}
  if(T==='k')h+=K?`<div class="xano"><p>💳 ${K.pg} de ${K.n} prestações · já pagaste <b>${eur(K.pago)}</b>${K.e?' com a entrada':''}</p><p>${K.acabou?'✅ Prestações terminadas em '+mes(K.fim)+(K.f?`. Valor final: ${eur(K.f)}`:''):`Faltam <b>${eur(K.falta)}</b>${K.f?' com o valor final':''} · termina em ${mes(K.fim)}`}</p><p>Total do crédito: ${eur(K.tot)}</p></div>`:'<p><small>Escreve a prestação, o mês da primeira e o número de prestações.</small></p>';
  return h}
// tudo o que o carro já custou: compra + o que está registado
function aqTot(ck,M){const A=S.aq[ck]||{},K=credito(ck),c=A.t==='c'&&A.v>0?A.v:K?K.pago:0;if(!c)return '';const o=Object.values(M).reduce((a,x)=>a+x.e+x.mf+x.fx,0);
  return `<p>🚗 Com a compra: <b>${eur(c+o)}</b> até hoje <small>(${A.t==='c'?'custo inicial':'entrada e prestações pagas'} ${eur(c)} + energia, seguro, IUC, inspeção e manutenção ${eur(o)})</small></p>`}
const kmF=v=>Math.round(v).toLocaleString('pt-PT');
function ctHtml(ck){const M=custoMeses(ck),ms=Object.keys(M).sort().reverse().slice(0,12);if(!ms.length)return '<p><small>Ainda sem dados deste carro: regista carregamentos, km do mês, datas ou faturas.</small></p>';
  const y=String(new Date().getFullYear()),Y=Object.entries(M).filter(([m])=>m.startsWith(y)).map(x=>x[1]),sm=k=>Y.reduce((a,o)=>a+o[k],0);
  const mes=m=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'short',year:'2-digit'});
  const cr=ms.some(m=>M[m].cr),ef=Y.reduce((a,o)=>a+(o.ef||0),0);const ek=(t,km)=>km>0?eur(t/km*100)+'/100 km':'–';
  return kpi([[`Em ${y}`,(ef?'~':'')+eur(sm('t')),ef?`inclui ~${eur(ef)} estimados`:'tudo somado'],['Por 100 km',sm('km')>0?eur(Y.reduce((a,o)=>a+(o.km?o.t:0),0)/sm('km')*100):'–',kmF(sm('km'))+' km']])+`${segAno(ck)?'':'<p><b class="xmais">Falta o seguro:</b> abre «Seguro, IUC e inspeção» e escreve o custo por ano.</p>'}`+sec('ctd','Em que gastei',`energia ${Math.round(sm('t')?sm('e')/sm('t')*100:0)} %`,`<ul class="xval">${[['Energia','e'],['Seguro','sg'],['IUC e inspeção','fi'],['Manutenção','mf'],['Crédito','cr']].map(([n,k])=>[n,k==='fi'?sm('fx')-sm('sg'):sm(k)]).filter(([,v])=>v>0).map(([n,v])=>`<li><span>${n}</span><b>${eur(v)}</b></li>`).join('')}${Y.length?`<li><span>Média por mês</span><b>${eur(sm('t')/Y.length)}</b></li>`:''}</ul>${ef?`<p><small>Há meses com menos carregamentos do que os km pedem. Para esses, somei ~${eur(ef)} de energia, com o consumo normal do carro.</small></p>`:''}${aqTot(ck,M)}`)+sec('ctm','Mês a mês',`${mes(ms[0])}: ${eur(M[ms[0]].t)}`,`
<div class="xtw"><table><thead><tr><th>Mês</th><th>Km</th><th>Energia</th><th class="xsd">Seguro</th><th class="xsd">IUC e inspeção</th><th class="xsd">Manutenção</th>${cr?'<th class="xsd">Crédito</th>':''}<th class="xsm">Resto</th><th>Total</th><th class="xsd">Por km</th></tr></thead><tbody>${ms.map(m=>{const o=M[m];return `<tr><td>${mes(m)}</td><td>${o.km?(o.kr?'':'~')+kmF(o.km):'–'}</td><td>${o.ef?'~':''}${eur(o.e)}</td><td class="xsd">${eur(o.sg)}</td><td class="xsd">${eur(o.fx-o.sg)}</td><td class="xsd">${o.mf?eur(o.mf):'–'}</td>${cr?`<td class="xsd">${o.cr?eur(o.cr):'–'}</td>`:''}<td class="xsm">${eur(o.t-o.e)}</td><td><b>${o.ef?'~':''}${eur(o.t)}</b></td><td class="xsd">${ek(o.t,o.km)}</td></tr>`}).join('')}</tbody></table></div>
<p><small>O seguro, o IUC e a inspeção são o custo por ano a dividir por 12, em todos os meses desde que tens o carro (com o valor atual). Km com ~ são estimados pela energia; escreve-os em Km para serem certos.</small></p>`)}
// poupança acumulada: km desde que tens o carro × (custo por km a combustível − custo por km elétrico real)
// comparação com gasóleo: só no menu Carro; preço igual para todos, consumo equivalente por carro (S.die)
if(!S.die||typeof S.die!=='object')S.die={};if(!S.die.l||typeof S.die.l!=='object')S.die.l={};
const dieOf=ck=>{const f=S.fuel.t==='d'?S.fuel:{};return {t:'d',p:dpM(hojeD().slice(0,7)),l:S.die.l[ck]||(f.t?flOf(ck):6)}};
const CBT='Preço vazio: usa a média de cada mês em Portugal (Comissão Europeia, Weekly Oil Bulletin, via DataHub). Se escreveres um preço, conta esse para todos os meses.';
// € por km em elétrico: real (com km); senão, consumo estimado × preço médio que pagaste por kWh; sem registos, preço de casa + 10 %
function ekOf(ck){const c=consumo(ck);if(c.ek!=null)return {v:c.ek,t:' reais, pelos teus carregamentos',n:''};const L=S.log.filter(s=>ckOf(s)===ck),b=L.reduce((a,s)=>a+bat(s),0),q=consUse(ck),qt=q.toLocaleString('pt-PT',{maximumFractionDigits:1})+' kWh/100 km';
  if(L.length>=5&&b>50){const p=L.reduce((a,s)=>a+s.c,0)/b;return {v:q/100*p,t:`, estimado: ${qt} × ${eur(p,3)}/kWh, a média do que pagaste com as perdas`,n:' <small>(com o preço médio que pagaste)</small>'}}
  return {v:q/100*hpOf(ck)*1.1,t:`, estimado: ${qt} × ${eur(hpOf(ck),3)}/kWh de casa + 10 % de perdas`,n:' <small>(estimado com o preço de casa)</small>'}}
function dieHtml(ck){const F=dieOf(ck),c=consumo(ck),ekF=F.l/100*F.p,EK=ekOf(ck),ekE=EK.v;
  const M=custoMeses(ck),y=String(new Date().getFullYear()),ok=Object.entries(M).filter(([,o])=>o.km>0).map(([m,o])=>[m,{...o,...(o.ef?{ee:1}:o.b>0?{}:{e:o.km*ekE,ee:1}),g:o.km*F.l/100*dpM(m)}]).sort((a,b)=>a[0]<b[0]?1:-1);
  const dif=v=>`<b class="${v>=0?'xmenos':'xmais'}">${v>=0?'+':'−'}${eur(Math.abs(v))}</b>`,lin=(n,km,e,ap,ee,g)=>`<tr><td>${n}</td><td>${ap?'~':''}${kmF(km)}</td><td>${ee?'~':''}${eur(e)}</td><td>${eur(g)}</td><td>${dif(g-e)}</td></tr>`;
  const Y=ok.filter(([m])=>m.startsWith(y)).map(x=>x[1]),so=k=>Y.reduce((a,o)=>a+o[k],0),mes=m=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'short',year:'2-digit'});
  const cfg=`<p><label>Gasóleo a <input type="number" id="xdip" min="0.5" max="4" step="0.001" inputmode="decimal" value="${S.die.px||''}" placeholder="${dpM(hojeD().slice(0,7)).toFixed(3).replace('.',',')}"> €/L</label></p><p><label>Carro equivalente gasta <input type="number" id="xdil" min="2" max="20" step="0.1" inputmode="decimal" value="${F.l}"> L/100 km</label></p><p><small>${CBT}</small></p>`;
  const v100=`<ul class="xval"><li><span>Elétrico${EK.n}</span><b>${eur(ekE*100)}</b></li><li><span>Gasóleo <small>(a ${eur(F.p,3)}/L)</small></span><b>${eur(ekF*100)}</b></li><li><span>${ekF>=ekE?'Poupas':'Pagas a mais'}</span><b class="${ekF>=ekE?'xmenos':'xmais'}">${eur(Math.abs(ekF-ekE)*100)}</b></li></ul>`;
  const tab=ok.length?`<div class="xtw"><table><thead><tr><th></th><th>Km</th><th>Elétrico</th><th>Gasóleo</th><th>Poupança</th></tr></thead><tbody>${Y.length?lin('<b>'+y+'</b>',so('km'),so('e'),Y.some(o=>!o.kr),Y.some(o=>o.ee),so('g')):''}${ok.slice(0,12).map(([m,o])=>lin(mes(m)+`<br><small>${eur(dpM(m),3)}/L</small>`,o.km,o.e,!o.kr,o.ee,o.g)).join('')}</tbody></table></div><p><small>Só energia, sem seguro, IUC nem manutenção. Os valores com ~ são estimados: nos meses com carregamentos em falta uso o consumo normal do carro.</small></p>`:'<p><small>Escreve os km em Km ou regista carregamentos para veres a comparação por mês.</small></p>';
  return {y,ano:Y.length?so('g')-so('e'):null,km:so('km'),v100,tab,cfg,d100:ekF-ekE,l:F.l}}
function pouHtml(ck){const D=dieHtml(ck),A=paHtml(ck),K=[];
  if(A.v!=null)K.push(['Desde que tens o carro',sgE(A.v),`${kmF(A.km)} km`,sgC(A.v)]);
  if(D.ano!=null)K.push([`Em ${D.y}`,sgE(D.ano),`${kmF(D.km)} km`,sgC(D.ano)]);
  if(!K.length)K.push([D.d100>=0?'Poupas':'Pagas a mais',eur(Math.abs(D.d100)*100),'em cada 100 km',sgC(D.d100)]);
  return `<h4>Poupança face ao gasóleo</h4>${kpi(K)}`+sec('p100','Por 100 km',`${D.d100>=0?'poupas':'pagas mais'} ${eur(Math.abs(D.d100)*100)}`,D.v100)+sec('pmes','Mês a mês','',D.tab)+sec('pcom','Desde a compra',A.mo?`${eur(A.v/A.mo)} por mês`:A.v==null?'por preencher':'',A.h)+sec('pcfg','Preço e consumo do gasóleo',`${String(D.l).replace('.',',')} L/100 km`,D.cfg)}
// poupança desde a compra
function paHtml(ck){const D=S.desde[ck]=S.desde[ck]||{},F=dieOf(ck),c=consumo(ck),odo=odoOf(ck);
  const EK=ekOf(ck),ekE=EK.v,km=D.km0!=null&&odo?odo-D.km0:null;
  if(km==null||km<=0)return {v:null,h:'<p>Para veres a poupança total, escreve os km que o carro tinha quando o compraste (Custos › Compra do carro; 0 se era novo) e o conta-quilómetros de hoje (em Km).</p>'};
  // km por mês desde a compra: os conhecidos, e o resto repartido por igual pelos outros meses
  const h0=hojeD().slice(0,7),ms=D.m&&D.m<=h0?Array.from({length:mDif(D.m,h0)+1},(_,i)=>mAdd(D.m,i)):[h0],KQ=kmMes(ck),kn=ms.map(m=>(KQ[m]||{}).km||0),sk=kn.reduce((a,v)=>a+v,0),nz=kn.filter(v=>!v).length;
  const kq=sk<km&&nz?kn.map(v=>v||(km-sk)/nz):kn.map(v=>v*km/(sk||1)),pm=ms.reduce((a,m,i)=>a+kq[i]*dpM(m),0)/km,cg=km*F.l/100*pm;
  const pou=cg-km*ekE,mo=D.m?Math.max(1,(new Date().getFullYear()-+D.m.slice(0,4))*12+new Date().getMonth()+1-+D.m.slice(5,7)):null;
  return {v:pou,km,mo,h:`<ul class="xval"><li><span>Em ${FN[F.t]} <small>(${String(F.l).replace('.',',')} L/100 km a ${eur(pm,3)}/L${S.die.px||ms.length<2?'':', média destes meses'})</small></span><b>${eur(cg)}</b></li><li><span>Em elétrico <small>(${eur(ekE*100)}/100 km${EK.t})</small></span><b>${eur(km*ekE)}</b></li><li><span>Poupança</span><b class="${sgC(pou)}">${sgE(pou)}</b></li></ul><p><small>Só energia. ${S.die.px?'':'Nos meses sem km escritos, reparte os km por igual e usa o preço médio do gasóleo de cada mês. '}O preço de casa muda-se em Mais › Preços.</small></p>`}}
function mtHtml(ck){const m=mtOf(ck),odo=odoOf(ck),pr=m.pr||{},ro=m.rot||{},rv=m.rev||{};
  const st=(f,n,u)=>f==null?'<small>ainda sem registo</small>':f<0?`<b class="xmais">passou ${kmF(-f)} ${u}</b>`:f<=n?`<b class="xmais">faltam ${kmF(f)} ${u}</b>`:`<small>faltam ${kmF(f)} ${u}</small>`;
  const fpr=pr.d?(pr.n||MTD.pr)-diasDe(pr.d):null,fro=ro.km!=null&&odo?ro.km+(ro.n||MTD.rot)-odo:null;
  const frd=rv.d?Math.round((new Date(rv.d+'T00:00').setDate(new Date(rv.d+'T00:00').getDate()+(rv.nd||MTD.revd))-new Date(hojeD()+'T00:00'))/864e5):null,frk=rv.km!=null&&odo?rv.km+(rv.nk||MTD.revk)-odo:null;
  const row=(t,st_,last,k)=>`<li><span><b>${t}</b><small>${st_}${last?' · '+last:''}</small></span><button type="button" class="cl xmtok" data-k="${k}">Feito hoje</button></li>`,inp=(k,mn,sp,v)=>`<input type="number" class="xmtn" data-k="${k}" min="${mn}" step="${sp}" inputmode="numeric" value="${v}">`,dl=d=>new Date(d+'T12:00').toLocaleDateString('pt-PT');
  return `<ul class="xval xmtl">${row('Pressão dos pneus',st(fpr,7,'dias'),pr.d?'última: '+dl(pr.d):'','pr')}${row('Rodar os pneus',st(fro,1000,'km'),ro.km!=null?'última aos '+kmF(ro.km)+' km':'','rot')}${row('Revisão',(frd!=null?st(frd,30,'dias'):'')+(frk!=null?' · '+st(frk,1000,'km'):'')||st(null),rv.d?'última: '+dl(rv.d)+(rv.km!=null?', '+kmF(rv.km)+' km':''):'','rev')}</ul>`+
    sec('mti','Mudar de quanto em quanto tempo','',`<ul class="xval"><li><span>Pressão dos pneus</span><span>${inp('pr.n',7,1,pr.n||MTD.pr)} dias</span></li><li><span>Rodar os pneus</span><span>${inp('rot.n',1000,500,ro.n||MTD.rot)} km</span></li><li><span>Revisão</span><span>${inp('rev.nd',30,1,rv.nd||MTD.revd)} dias</span></li><li><span>ou</span><span>${inp('rev.nk',1000,1000,rv.nk||MTD.revk)} km</span></li></ul><p><small>${odo?'':'Escreve o conta-quilómetros em Km para os lembretes por km. '}O aviso no telemóvel chega no dia da pressão, 30 e 7 dias antes da revisão, e às segundas quando faltam 1000 km ou menos.</small></p>`)}
function mfHtml(ck){const L_=S.mf.map((x,i)=>[x,i]).filter(([x])=>x.car===ck).sort((a,b)=>a[0].d<b[0].d?1:-1);if(!L_.length)return '<p><small>Ainda sem faturas deste carro.</small></p>';
  const TN={rev:'Revisão',pn:'Pneus novos',rot:'Rodar pneus',out:'Outra'};
  return `<ul class="xlgu">${L_.map(([x,i])=>`<li><span>${new Date(x.d+'T12:00').toLocaleDateString('pt-PT')}${x.km?' · '+kmF(x.km)+' km':''} · <b>${TN[x.t]||''}</b> ${esc(x.x||'')}</span><span><b>${eur(x.c||0)}</b>${x.img?` <button type="button" class="xmfv" data-i="${i}">📷</button>`:''}<button type="button" data-mfdel="${i}">✕</button></span>${x.img?`<img class="xmfimg" data-i="${i}" hidden alt="Fatura">`:''}</li>`).join('')}</ul>`}
function carFill(){if(!$('xcarp'))return;const ck=ckC();if($('xodo'))$('xodo').value=mtOf(ck).odo||'';{const D=S.desde[ck]||{},a=document.activeElement;if(a!==$('xpam'))$('xpam').value=D.m||'';if(a!==$('xpak'))$('xpak').value=D.km0??''}subs();
  {const A=S.aq[ck]||{},K=credito(ck);secv('aq',A.t==='c'&&A.v>0?eur(A.v):K?`${K.pg} de ${K.n} prestações`:'por preencher');const W=wbOf(ck);secv('wb',W.c>0?eur(W.c):'por preencher')}
  $('xkgl').innerHTML=kgHtml(ck);$('xaql').innerHTML=aqHtml(ck);$('xwbl').innerHTML=wbHtml(ck);$('xctl').innerHTML=ctHtml(ck);$('xpal').innerHTML=pouHtml(ck);$('xmtl').innerHTML=mtHtml(ck);$('xmfl').innerHTML=mfHtml(ck);if(!$('xmfd').value)$('xmfd').value=hojeD();if(typeof dtFill==='function')dtFill();lmFill()}
function lmFill(){const b=$('xlmx');if(!b)return;$('xlmo').checked=S.lmax.on!==false;$('xlmv').value=S.lmax.v;secv('al1',S.lmax.on!==false?`acima de ${eur(S.lmax.v)}`:'desligado');const v=S.lmax.v,ac=[...FAV].map(k=>KM.get(k)).filter(r=>r&&r[7]!=null&&r[7]>v);
  $('xlms').textContent=(ac.length?`Agora acima de ${eur(v)}: ${ac.map(r=>r[0]+' ('+eur(r[7],3)+')').join(', ')}. `:'Nenhum favorito está acima agora. ')+'O aviso chega no dia em que um favorito passa para cima do limite (recolha da manhã; precisa do SYNC_CODE).'}
document.addEventListener('change',e=>{const i=e.target;if(!i.id&&!(i.classList&&(i.classList.contains('xmtn')||i.classList.contains('xaq'))))return;const ck=ckC();
  if(i.id==='xcck'){carFill();return}
  if(i.classList.contains('xaq')){const A=S.aq[ck]=S.aq[ck]||{},k=i.dataset.k,v=k==='t'||k==='i'?i.value:nf(i.value);if(v===''||v==null||v<0)delete A[k];else A[k]=v;sv();setTimeout(()=>{const f=document.activeElement,q=f&&f.classList&&f.classList.contains('xaq')?f.dataset.k:null;carFill();const n=q&&document.querySelector(`#xaql [data-k="${q}"]`);if(n)n.focus()},0);return}
  if(i.id==='xdip'||i.id==='xdil'){const v=nf(i.value);if(i.id==='xdip'){if(v>0)S.die.px=v;else delete S.die.px;sv()}else if(v>0){S.die.l[ck]=v;sv()}carFill();return}
  if(i.id==='xwbc'||i.id==='xwbd'){wbOf(ck);const A=S.wb[ck]=S.wb[ck]||{};if(i.id==='xwbc'){const v=nf(i.value);if(v>=0&&v!=null)A.c=v;else delete A.c}else{const v=i.value;if(!v)delete A.d;else if(v>='2010-01'&&v<=hojeD().slice(0,7))A.d=v;else return}sv();setTimeout(()=>{const f=document.activeElement&&document.activeElement.id;carFill();if((f==='xwbc'||f==='xwbd')&&$(f))$(f).focus()},0);return}
  if(i.id==='xodo'){const v=nf(i.value);mtOf(ck).odo=v>0?v:undefined;mtOf(ck).odod=hojeD();sv();carFill();return}
  if(i.id==='xpam'||i.id==='xpak'){const D=S.desde[ck]=S.desde[ck]||{};if(i.id==='xpam')D.m=i.value||undefined;else{const v=nf(i.value);D.km0=v==null?undefined:v}sv();carFill();return}
  if(i.id==='xlmo'||i.id==='xlmv'){const v=nf($('xlmv').value);S.lmax={on:$('xlmo').checked,v:v!=null&&v>0?v:0.35};sv();lmFill();return}
  if(i.classList.contains('xmtn')){const [a,b]=i.dataset.k.split('.'),v=nf(i.value);const m=mtOf(ck);m[a]=m[a]||{};if(v>0)m[a][b]=v;sv();carFill()}});
let MFI=null;
document.addEventListener('change',e=>{if(e.target.id!=='xmfi')return;const f=e.target.files[0];if(!f)return;const im=new Image();im.onload=()=>{const k=Math.min(1,900/Math.max(im.width,im.height)),c=document.createElement('canvas');c.width=Math.round(im.width*k);c.height=Math.round(im.height*k);c.getContext('2d').drawImage(im,0,0,c.width,c.height);MFI=c.toDataURL('image/jpeg',0.6);URL.revokeObjectURL(im.src);$('xmfm').textContent='📷 foto pronta ('+Math.round(MFI.length*0.75/1024)+' KB)'};im.src=URL.createObjectURL(f)});
document.addEventListener('click',e=>{const t=e.target;if(!t.closest)return;const ck=ckC();
  const ok=t.closest('.xmtok');if(ok){const m=mtOf(ck),k=ok.dataset.k,odo=odoOf(ck);m[k]=m[k]||{};if(k!=='rot')m[k].d=hojeD();if(k!=='pr'&&odo)m[k].km=odo;sv();carFill();toast('Registado: feito hoje.');return}
  if(t.id==='xmfs'){const c=nf($('xmfc').value),d=$('xmfd').value,km=nf($('xmfk').value),tp=$('xmft').value;if(c==null||!d){$('xmfm').textContent='Escreve a data e o valor.';return}
    const x={car:ck,d,t:tp,x:$('xmfx').value.trim(),c:Math.round(c*100)/100};if(km)x.km=km;if(MFI)x.img=MFI;S.mf.push(x);
    const m=mtOf(ck);if(tp==='rev'){m.rev=m.rev||{};if(!m.rev.d||d>=m.rev.d){m.rev.d=d;if(km)m.rev.km=km}}if((tp==='rot'||tp==='pn')&&km){m.rot=m.rot||{};m.rot.km=Math.max(km,m.rot.km||0)}
    MFI=null;['xmfc','xmfk','xmfx','xmfi'].forEach(k=>$(k).value='');$('xmfm').textContent='Fatura guardada.';sv();carFill();return}
  const v=t.closest('.xmfv');if(v){const im=document.querySelector(`.xmfimg[data-i="${v.dataset.i}"]`);if(im){if(!im.src)im.src=S.mf[+v.dataset.i].img;im.hidden=!im.hidden}return}
  const dl=t.closest('button[data-mfdel]');if(dl){if(confirmar(dl)){S.mf.splice(+dl.dataset.mfdel,1);sv();carFill()}return}
  if(t.id==='xxls'){xlsx();return}});
// ---- Excel (.xlsx feito aqui, sem bibliotecas: ZIP sem compressão)
function xlsx(){const xe=v=>String(v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g,'');
  const col=n=>{let s='';n++;while(n){const r=(n-1)%26;s=String.fromCharCode(65+r)+s;n=(n-1-r)/26}return s};
  const sheet=rows=>`<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>${rows.map((r,i)=>`<row r="${i+1}">${r.map((v,j)=>v==null||v===''?'':typeof v==='number'&&isFinite(v)?`<c r="${col(j)}${i+1}"${i===0?' s="1"':''}><v>${Math.round(v*1000)/1000}</v></c>`:`<c r="${col(j)}${i+1}" t="inlineStr"${i===0?' s="1"':''}><is><t>${xe(v)}</t></is></c>`).join('')}</row>`).join('')}</sheetData></worksheet>`;
  const SH=[],TN={rev:'Revisão',pn:'Pneus novos',rot:'Rodar pneus',out:'Outra'},cars=['kia','ford'].concat(S.log.some(s=>s.car==='out')?['out']:[]),nm=ck=>XV[ck].n.replace(/ \(.*/,'');
  const R=[['Carro','Mês','Km','Km estimados?','kWh','Energia registada €','Energia em falta (estimada) €','Seguro €/12','IUC+inspeção €/12','Manutenção €','Crédito €','Total €','€/100 km']];
  cars.forEach(ck=>{const M=custoMeses(ck);Object.keys(M).sort().forEach(m=>{const o=M[m];R.push([nm(ck),m,Math.round(o.km),o.km&&!o.kr?'sim':'',o.kwh,o.er,o.ef||'',o.sg,o.fx-o.sg,o.mf,o.cr,o.t,o.km?o.t/o.km*100:''])})});SH.push(['Resumo por mês',R]);
  cars.forEach(ck=>{const r=[['Data','Tipo','Posto','Cidade','Operador','Ficha','kWh','Custo €','€/kWh','Conta-km']];S.log.filter(s=>s.car===ck).forEach(s=>r.push([s.d.replace('T',' '),s.solar?'Solar':s.casa?'Casa':'Posto',s.n||'',s.l||'',s.o||'',s.f||'',s.kwh,s.c,s.kwh?s.c/s.kwh:'',s.km||'']));SH.push([nm(ck).slice(0,31),r])});
  const mf=[['Carro','Data','Km','Tipo','Descrição','Valor €']];S.mf.slice().sort((a,b)=>a.d<b.d?-1:1).forEach(x=>mf.push([nm(x.car),x.d,x.km||'',TN[x.t]||'',x.x||'',x.c||0]));SH.push(['Manutenção',mf]);
  const dt=[['Carro','Item','Data','Custo €']],DN={seg:'Seguro',iuc:'IUC',ipo:'Inspeção'};cars.forEach(ck=>{const D=S.dt&&S.dt[ck]||{};Object.keys(DN).forEach(k=>{const x=D[k];if(x&&(x.d||x.c!=null))dt.push([nm(ck),DN[k],x.d||'',x.c??''])})});SH.push(['Seguro, IUC, inspeção',dt]);
  const F={'[Content_Types].xml':`<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>${SH.map((s,i)=>`<Override PartName="/xl/worksheets/sheet${i+1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>`).join('')}</Types>`,
   '_rels/.rels':'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
   'xl/workbook.xml':`<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>${SH.map((s,i)=>`<sheet name="${xe(s[0].replace(/[\\/?*\[\]:]/g,' '))}" sheetId="${i+1}" r:id="rId${i+1}"/>`).join('')}</sheets></workbook>`,
   'xl/_rels/workbook.xml.rels':`<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${SH.map((s,i)=>`<Relationship Id="rId${i+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet${i+1}.xml"/>`).join('')}<Relationship Id="rId${SH.length+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>`,
   'xl/styles.xml':'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="2"><xf/><xf fontId="1" applyFont="1"/></cellXfs></styleSheet>'};
  SH.forEach((s,i)=>F[`xl/worksheets/sheet${i+1}.xml`]=sheet(s[1]));
  const blob=zipStore(F),a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`carros_${hojeD()}.xlsx`;document.body.appendChild(a);a.click();setTimeout(()=>{URL.revokeObjectURL(a.href);a.remove()},2000);toast('Excel criado: '+a.download)}
const CRCT=(()=>{const t=new Uint32Array(256);for(let n=0;n<256;n++){let c=n;for(let k=0;k<8;k++)c=c&1?0xEDB88320^(c>>>1):c>>>1;t[n]=c>>>0}return t})();
function zipStore(F){const te=new TextEncoder(),P=[],C=[];let off=0;
  for(const [n,s] of Object.entries(F)){const nb=te.encode(n),d=te.encode(s);let c=0xFFFFFFFF;for(let i=0;i<d.length;i++)c=CRCT[(c^d[i])&255]^(c>>>8);c=(c^0xFFFFFFFF)>>>0;
    const h=new DataView(new ArrayBuffer(30));h.setUint32(0,0x04034b50,true);h.setUint16(4,20,true);h.setUint16(6,0x0800,true);h.setUint32(14,c,true);h.setUint32(18,d.length,true);h.setUint32(22,d.length,true);h.setUint16(26,nb.length,true);
    const g=new DataView(new ArrayBuffer(46));g.setUint32(0,0x02014b50,true);g.setUint16(4,20,true);g.setUint16(6,20,true);g.setUint16(8,0x0800,true);g.setUint32(16,c,true);g.setUint32(20,d.length,true);g.setUint32(24,d.length,true);g.setUint16(28,nb.length,true);g.setUint32(42,off,true);
    P.push(h,nb,d);C.push(g,nb);off+=30+nb.length+d.length}
  const cs=C.reduce((a,x)=>a+(x.byteLength),0),e=new DataView(new ArrayBuffer(22));e.setUint32(0,0x06054b50,true);e.setUint16(8,C.length/2,true);e.setUint16(10,C.length/2,true);e.setUint32(12,cs,true);e.setUint32(16,off,true);
  return new Blob([...P,...C,e],{type:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'})}

// ---- viagem longa: só postos rápidos, perto da estrada (desvio até 3 km), paragens curtas (carregar até 80 %)
if(!S.vl||typeof S.vl!=='object')S.vl={on:false,kw:100};
function vlFill(){if(!$('xvl'))return;$('xvl').checked=!!S.vl.on;$('xvlk').value=S.vl.kw;$('xvlk').disabled=!S.vl.on;
  $('xvlm').textContent=S.vl.on?`Paragens só em postos de ${S.vl.kw} kW ou mais, a ≤ ${VLD} km da estrada (áreas de serviço e nós de autoestrada), a carregar até ${$('rbc')?$('rbc').value:80} %: paragens curtas, na parte rápida da curva.`:''}
document.addEventListener('change',e=>{const t=e.target;if(t.id!=='xvl'&&t.id!=='xvlk')return;
  if(t.id==='xvl'){S.vl.on=t.checked;const b=$('rbc');if(b){if(t.checked){S.vl.prev=b.value;if(+b.value>80||!b.value)b.value=80}else if(S.vl.prev){b.value=S.vl.prev}}}
  else{const v=nf(t.value);if(v>=22)S.vl.kw=Math.min(400,v)}
  sv();vlFill();if(typeof RT!=='undefined'&&RT&&RT.at&&$('ro').value&&$('rd').value)try{rota()}catch(e){}});

// ---- resumo do mês (o mesmo que chega ao telemóvel no último dia): nos 3 primeiros dias mostra o mês anterior
// números em destaque: [nome, valor, nota, classe]
// secção que abre ao tocar: título, resumo curto à direita e o resto lá dentro; lembra as que estão abertas
const SECO=new Map();document.addEventListener('toggle',e=>{const d=e.target;if(d.dataset&&d.dataset.sk)SECO.set(d.dataset.sk,d.open)},true);
const sec=(k,t,v,b,ab)=>b?`<details class="xsec" data-sk="${k}" ${(SECO.has(k)?SECO.get(k):ab)?'open':''}><summary><span>${t}</span><em>${v||''}</em></summary><div class="xsb">${b}</div></details>`:'';
const secv=(k,v)=>{const e=document.querySelector(`details[data-sk="${k}"]>summary>em`);if(e)e.innerHTML=v};
const kpi=A=>`<div class="xkpi">${A.map(([n,v,s,c])=>`<div><span>${n}</span><b class="${c||''}">${v}</b>${s?`<small>${s}</small>`:''}</div>`).join('')}</div>`;
const sgE=v=>(v>=0?'+':'−')+eur(Math.abs(v)),sgC=v=>v>=0?'xmenos':'xmais';
// gráfico: gasto por mês (casa e fora), últimos 12 meses; tocar num mês abre o cartão desse mês
function gasHtml(){const h0=hojeD().slice(0,7),ms=Array.from({length:12},(_,i)=>mAdd(h0,i-11)),V=ms.map(m=>{let c=0,f=0;S.log.forEach(s=>{if(s.d.slice(0,7)===m){if(s.casa)c+=s.c;else f+=s.c}});return {m,c,f,t:c+f}});
  const i0=V.findIndex(v=>v.t>0);if(i0<0||V.filter(v=>v.t>0).length<2)return '';const W=V.slice(Math.min(i0,6)),mx=Math.max(...W.map(v=>v.t)),im=W.findIndex(v=>v.t===mx),H=130;
  const nm=(m,o)=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',o);
  return `<h4>Gasto por mês</h4><div class="xgr"><p class="xgl"><span><i class="xg1"></i> Em casa</span><span><i class="xg2"></i> Fora de casa</span></p><div class="xgrb">${W.map((v,i)=>{const a=`${nm(v.m,{month:'long',year:'numeric'})}: ${eur(v.t)} (casa ${eur(v.c)}, fora ${eur(v.f)})`;
    return `<button type="button" data-gm="${v.m}" data-gt="${a}" aria-label="${a}. Abrir o mês"><em>${v.t>0&&(i===im||i===W.length-1)?Math.round(v.t)+' €':''}</em>${v.f>0?`<i class="xg2" style="height:${Math.max(2,v.f/mx*H).toFixed(1)}px"></i>`:''}${v.c>0?`<i class="xg1" style="height:${Math.max(2,v.c/mx*H).toFixed(1)}px"></i>`:''}<span>${nm(v.m,{month:'short'}).replace('.','').slice(0,3)}</span></button>`}).join('')}</div><p class="xgt2" aria-live="polite">Toca num mês para abrir os detalhes.</p></div>`}
const gTip=e=>{const b=e.target.closest&&e.target.closest('button[data-gm]');if(!b)return;const p=b.closest('.xgr').querySelector('.xgt2');p.textContent=b.dataset.gt.replace(/^./,c=>c.toUpperCase())};
document.addEventListener('pointerover',gTip);document.addEventListener('focusin',gTip);
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('button[data-gm]');if(b){const d=document.querySelector(`#xlgl details[data-rm="${b.dataset.gm}"]`);if(d){const g=d.closest('details.xsec');if(g)g.open=true;d.open=true;d.scrollIntoView({behavior:'smooth',block:'center'})}}
  const f=e.target.closest&&e.target.closest('button[data-lf]');if(f){LGF=f.dataset.lf;logFill();const n=document.querySelector(`button[data-lf="${LGF}"]`);if(n)n.focus({preventScroll:true})}});
let MDT='';const mesDet=()=>MDT;
function mesHtml(){MDT='';const t=new Date(),dd=t.getDate();const ref=dd<=3?new Date(t.getFullYear(),t.getMonth()-1,15):t,m=ref.toISOString().slice(0,7);
  const L_=S.log.filter(s=>s.d.slice(0,7)===m);if(!L_.length)return '';const F=S.fuel;let tot=0,co=0,caro=0,kdc=0,kall=0,kmt=0,est=false,fpo=0,nfo=0,fal=0;
  const nm=new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'long'});const rows=[];
  ['kia','ford','out'].forEach(ck=>{const S_=L_.filter(s=>s.car===ck);if(!S_.length)return;const fo=S_.filter(s=>!s.casa),pg=S_.reduce((a,s)=>a+s.c,0),kr=(kmMes(ck)[m]||{}).km||null,km=kr||S_.reduce((a,s)=>a+bat(s),0)/consUse(ck)*100,cb=km*flOf(ck)/100*fpM(m);
    const fa=(falta(ck,m)||{e:0}).e;fal+=fa;tot+=pg;co+=cb;kmt+=km;if(!kr)est=true;nfo+=fo.length;fpo+=fo.reduce((a,s)=>a+emCasa(s)-s.c,0);fo.forEach(s=>{caro+=Math.max(0,s.c-emCasa(s));if(s.dc)kdc+=s.kwh});kall+=S_.reduce((a,s)=>a+s.kwh,0);
    rows.push(`<p>🚗 <b>${esc(XV[ck].n.replace(/ \(.*/,''))}</b>: ${eur(pg)} · ${kr?'':'~'}${Math.round(km)} km${km?` · ${fa?'~':''}${eur((pg+fa)/km*100)}/100 km`:''}${fo.length?` · fora de casa ${(v=>v>=0?'+'+eur(v):'−'+eur(-v))(fo.reduce((a,s)=>a+emCasa(s)-s.c,0))}`:''}</p>`)});
  tot=L_.reduce((a,s)=>a+s.c,0);
  const fx=L_.filter(s=>!s.casa&&s.kwh>=3),b=fx.length?fx.reduce((a,s)=>s.c/s.kwh<a.c/a.kwh?s:a):null;
  const dica=caro>=2?`Pagaste ${eur(caro)} a mais em postos mais caros do que casa: quando der, carrega em casa.`:kall&&kdc/kall>0.4?`${Math.round(kdc/kall*100)} % foi em DC rápido: em viagem, para aos 80 %.`:!['kia','ford'].some(ck=>kmMes(ck)[m])?'Escreve os km de cada carro neste mês (em Carro › Km).':'Bom mês! Confirma os favoritos e o limite de preço em Mais › Avisos.';
  MDT=sec('md',`Detalhes de ${nm}`,`${(est?'~':'')+kmF(Math.round(kmt))} km`,`<ul class="xval"><li><span>Quilómetros${est?' <small>(estimados pela energia)</small>':''}</span><b>${kmF(Math.round(kmt))} km</b></li><li><span>Por 100 km</span><b>${kmt?(fal?'~':'')+eur((tot+fal)/kmt*100):'–'}</b></li>${fal?`<li><span>Carregamentos em falta <small>(estimativa, com o consumo normal)</small></span><b>~${eur(fal)}</b></li>`:''}${nfo?`<li><span>Fora de casa, face a carregar em casa</span><b class="${sgC(fpo)}">${sgE(fpo)}</b></li>`:''}</ul><div class="xano">${rows.length>1?rows.join(''):''}${b?`<p>🏆 Mais barato fora: ${esc(b.n||'posto')} a ${eur(b.c/b.kwh,3)}/kWh</p>`:''}<p>💡 ${dica}</p></div>`);
  return `<h4>${nm.replace(/^./,c=>c.toUpperCase())}${dd<=3?'':' até hoje'}</h4>${kpi([['Gastaste',eur(tot),`${L_.length} ${L_.length===1?'carregamento':'carregamentos'}`],[`Poupança face ${F.t==='g'?'à gasolina':'ao gasóleo'}`,sgE(co-tot-fal),fal?'estimada: faltam carregamentos':'',sgC(co-tot-fal)]])}`}
// ---- app instalável
let BIP=null;
addEventListener('beforeinstallprompt',e=>{e.preventDefault();BIP=e;const b=$('xinst');if(b)b.hidden=false});
function instalar(){if(BIP){BIP.prompt();BIP.userChoice.finally(()=>{BIP=null;$('xinst').hidden=true});return}
  toast(/iphone|ipad/i.test(navigator.userAgent)?'No iPhone: Safari > Partilhar > Adicionar ao ecrã principal.':'Usa o menu do browser > Instalar app (ou Adicionar ao ecrã principal).')}
if('serviceWorker' in navigator&&location.protocol==='https:')navigator.serviceWorker.register('sw.js').catch(()=>{});
// aviso de versão nova: compara a versão desta página com a publicada (versao.txt), ao voltar à janela e de 10 em 10 minutos
const VER='__VERSAO__';let VERT=0;
async function verNova(){if(!/^https?:$/.test(location.protocol)||document.hidden||Date.now()-VERT<60000||$('xver'))return;VERT=Date.now();
  try{const r=await fetch('versao.txt',{cache:'no-store',redirect:'manual'});if(r.type==='opaqueredirect'){if($('xver'))return;const d=document.createElement('div');d.id='xver';d.setAttribute('role','status');d.innerHTML='<span>A tua sessão terminou.</span> <button type="button">Entrar</button>';d.querySelector('button').onclick=()=>location.reload();document.body.appendChild(d);return}if(!r.ok)return;const e=(await r.text()).trim();if(!/^[0-9a-f]{12}$/.test(e)||e===VER)return;
    const d=document.createElement('div');d.id='xver';d.setAttribute('role','status');d.innerHTML='<span>🔄 Há uma versão nova do site.</span> <button type="button">Atualizar</button>';d.querySelector('button').onclick=()=>location.reload();document.body.appendChild(d)}catch(e){}}
setTimeout(verNova,3000);setInterval(verNova,600000);document.addEventListener('visibilitychange',verNova);addEventListener('focus',verNova);
addEventListener('offline',()=>toast('Sem rede: estás a ver a última versão guardada. Os favoritos (★) continuam disponíveis.'));
// ---- ao vivo por ficha (função /estado) e ocupação habitual (ocupacao.json, recolhido de 3 em 3 horas)
const ST_PT={AVAILABLE:'livre',CHARGING:'a carregar',OUTOFORDER:'fora de serviço',UNKNOWN:'sem estado'};
function vivo(el,j){estV(el,j);if(!el||!j||!Array.isArray(j.fichas)||!j.fichas.length)return;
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
function ocUpd(){document.querySelectorAll('.xocw[data-k]').forEach(el=>{const r=rDe(el,el.dataset.k);if(r)el.innerHTML=ocHtml(r)})}
// ---- registo de carregamentos
if(!Array.isArray(S.log))S.log=[];
const hojeL=()=>{const d=new Date();d.setMinutes(d.getMinutes()-d.getTimezoneOffset());return d.toISOString().slice(0,16)};
const nf=v=>{const x=parseFloat(String(v).replace(',','.'));return isNaN(x)?null:x};
const lossHome=()=>lossP(carK(),false,S.hk);
// custo em casa da mesma energia na bateria: kWh do carregador sem as perdas dele, com as perdas de casa
const ckOf=s=>XV[s.car]?s.car:carK();
const lossCh=s=>s.casa?lossP(ckOf(s),false,hkOf(ckOf(s))):s.dc?lossP(ckOf(s),true,100):lossP(ckOf(s),false,11);
const emCasa=s=>s.casa?s.c:s.kwh/(1+lossCh(s))*(1+lossP(ckOf(s),false,hkOf(ckOf(s))))*hpOf(ckOf(s));
const bat=s=>s.kwh/(1+lossCh(s));  // energia que entrou na bateria
if(!S.fuel||typeof S.fuel!=='object')S.fuel={t:'g',p:1.70,l:6};if(!S.cons||typeof S.cons!=='object')S.cons={};
// preço do combustível: média de cada mês em Portugal (window.COMB); se escreveres um preço (px), usa esse em todos os meses
function cbM(m,t){const C=window.COMB&&window.COMB.m;if(!C)return null;const k=Object.keys(C).sort();if(!k.length)return null;return C[C[m]?m:m>k[0]?k[k.length-1]:k[0]][t==='d'?1:0]}
function fpM(m){return S.fuel.px||cbM(m,S.fuel.t)||S.fuel.p}
function dpM(m){return S.die.px||(S.fuel.t==='d'&&S.fuel.px)||cbM(m,'d')||S.die.p||1.91}
function flOf(ck){return (S.fuel.lc&&S.fuel.lc[ck])||S.fuel.l||6}  // L/100 km do carro a combustível equivalente a cada carro
const CSD={ford:18,kia:17,out:18};  // consumo de referência (kWh/100 km na bateria) até haver registos com km
// consumo real: energia na bateria carregada entre a primeira e a última leitura do conta-quilómetros, a dividir pelos km
if(!S.kmm||typeof S.kmm!=='object')S.kmm={};
// km de cada mês: primeiro os escritos por ti; senão, os do conta-quilómetros guardado nos carregamentos (e faturas), se cobrir pelo menos 80 % do mês
let KMC={},KMK='';
function kmMes(ck){const k=[S.ts,S.log.length,S.mf&&S.mf.length].join('|');if(k!==KMK){KMK=k;KMC={}}if(KMC[ck])return KMC[ck];const R={};
  const pt=[];S.log.forEach(s=>{if(s.car===ck&&s.km>0)pt.push([Date.parse(s.d),s.km])});(S.mf||[]).forEach(x=>{if(x.car===ck&&x.km>0&&x.d)pt.push([Date.parse(x.d+'T12:00'),x.km])});
  const mo=S.mt&&S.mt[ck];if(mo&&mo.odo>0&&mo.odod)pt.push([Date.parse(mo.odod+'T12:00'),mo.odo]);
  const L_=[];pt.filter(p=>isFinite(p[0])).sort((a,b)=>a[0]-b[0]||a[1]-b[1]).forEach(p=>{const u=L_[L_.length-1];if(!u||(p[1]>=u[1]&&p[0]>u[0]))L_.push(p)});
  if(L_.length>1){const a=L_[0][0],b=L_[L_.length-1][0],V=x=>{for(let i=1;i<L_.length;i++)if(x<=L_[i][0]){const p=L_[i-1],q=L_[i];return p[1]+(q[1]-p[1])*(x-p[0])/(q[0]-p[0])}return L_[L_.length-1][1]};
    const d=new Date(a);d.setDate(1);d.setHours(0,0,0,0);while(d.getTime()<=b){const i=d.getTime(),m=d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0');d.setMonth(d.getMonth()+1);const f=Math.min(d.getTime(),Math.max(Date.now(),b)),x=Math.max(i,a),y=Math.min(f,b),v=Math.round(V(y)-V(x));if(v>0&&(y-x)/(f-i)>=.8)R[m]={km:v,lido:1}}}
  Object.entries(S.kmm[ck]||{}).forEach(([m,v])=>{if(v>0)R[m]={km:v}});return KMC[ck]=R}
// km por mês (registo mensal): usado quando não há leituras do conta-quilómetros suficientes
// mês com km mas com menos de 80 % da energia que o carro gasta normalmente: faltam carregamentos. Estima a energia e o custo que faltam
function falta(ck,m){const k=(kmMes(ck)[m]||{}).km,F=KMC['f'+ck]=KMC['f'+ck]||{};if(!(k>0))return null;if(m in F)return F[m];
  if(KMC['p'+ck]==null){const A=S.log.filter(s=>s.car===ck),b=A.reduce((a,s)=>a+bat(s),0);KMC['p'+ck]=A.length>=5&&b>50?A.reduce((a,s)=>a+s.c,0)/b:hpOf(ck)*(1+lossP(ck,false,hkOf(ck)))}
  const b=S.log.reduce((a,s)=>s.car===ck&&s.d.slice(0,7)===m?a+bat(s):a,0),q=k*(CSD[ck]||18)/100;return F[m]=b<q*.8?{b:q-b,e:(q-b)*KMC['p'+ck]}:null}
function consMes(ck){if(!Object.values(S.kmm[ck]||{}).some(v=>v>0))return null;const m=kmMes(ck);let km=0,E=0,W=0,C=0,n=0,inc=0;Object.entries(m).forEach(([mm,{km:k}])=>{if(!(k>0))return;if(falta(ck,mm)){inc=1;return}const L_=S.log.filter(s=>s.car===ck&&s.d.slice(0,7)===mm);if(!L_.length)return;km+=k;L_.forEach(s=>{E+=bat(s);W+=s.kwh;C+=s.c;n++})});
  return km>=50&&E>0?{n,km,cb:E/km*100,cw:W/km*100,aut:XV[ck].kwh/(E/km*100)*100,ek:C/km,mes:1}:inc?{n:0,inc:1}:null}
function consumo(ck){const L_=S.log.filter(s=>ckOf(s)===ck&&s.car===ck).sort((a,b)=>a.d<b.d?-1:1),ix=L_.map((s,i)=>s.km?i:-1).filter(i=>i>=0);
  const cm=consMes(ck);if(cm)return cm;
  if(ix.length<2)return {n:ix.length};const i0=ix[0],i1=ix[ix.length-1],km=L_[i1].km-L_[i0].km;if(km<50)return {n:ix.length,km};
  let E=0,W=0,C=0;for(let i=i0+1;i<=i1;i++){E+=bat(L_[i]);W+=L_[i].kwh;C+=L_[i].c}if(E/km*100<.8*(CSD[ck]||18))return {n:i1-i0,km,inc:1};return {n:i1-i0,km,cb:E/km*100,cw:W/km*100,aut:XV[ck].kwh/(E/km*100)*100,ek:C/km}}
const consUse=ck=>{const c=consumo(ck);return c.cb?c.cb:CSD[ck]||18};
const FN={g:'gasolina',d:'gasóleo'};
const CN={ford:'Ford',kia:'Kia',out:'Outro carro'};
const carSel=(cls,v)=>`<select class="${cls}">${Object.keys(XV).map(k=>`<option value="${k}" ${k===v?'selected':''}>${esc(XV[k].n.replace(/ \(.*/,''))}</option>`).join('')}</select>`;
// custo de um carregamento real: kWh × preço + ativação + minutos (estimados pela potência média, se o posto cobrar ao minuto)
function regCusto(c,kwh,ck,min){if(!c||c.p==null||!kwh)return null;const V=XV[ck]||XV[carK()];
  const kw=Math.max(1,Math.min(c.kw||(isDC(c)?50:11),isDC(c)?Math.max(...V.dc.map(x=>x[1]))*0.75:V.ac));
  const m=min!=null?min:c.mn?kwh/kw*60:0;return {tot:kwh*c.p+(c.fee||0)+(c.mn||0)*m,m,en:kwh*c.p}}
function regForm(r){const b=custo(r),cs=conns(r),j=b?b.j:0,ck=carK();
  return `<div class="xlg" hidden data-k="${esc(key(r))}"><b>⚡ Carreguei aqui</b>
<label>Carro ${carSel('xlgcar',ck)}</label>
<label>Ficha <select class="xlgf">${cs.map((c,k)=>`<option value="${k}" ${k===j?'selected':''}>${esc(c.f)} ${c.kw?c.kw+' kW':''}</option>`).join('')}</select></label>
<label>Cartão <select class="xlgcd"></select></label>
<label><b>kWh carregados</b> <input type="number" class="xlgk" min="0" step="0.01" inputmode="decimal" placeholder="o que a app mostra no fim"></label>
<div class="xlgv"></div>
<details class="xlgx"><summary>Mais (data, quilómetros, custo, minutos)</summary>
<label>Data <input type="datetime-local" class="xlgd" value="${hojeL()}"></label>
<label>Conta-quilómetros (km) <input type="number" class="xlgkm" min="0" step="1" inputmode="numeric" placeholder="opcional"></label>
<label>Minutos ligado <input type="number" class="xlgmn" min="0" step="1" inputmode="numeric" placeholder="só conta se o posto cobrar ao minuto"></label>
<label>Custo total (€) <input type="number" class="xlgc" min="0" step="0.01" inputmode="decimal" placeholder="calculado"></label>
<small>O custo é calculado com o preço da ficha e do cartão escolhidos. Escreve aqui o valor da app só se for diferente. Com os quilómetros, o site calcula o consumo real do carro.</small></details>
<button type="button" class="xlgs go">Guardar</button></div>`}
// cartões possíveis na ficha escolhida, do mais barato para o mais caro
function regCart(box,r,j,ck){const l=box.querySelector('.xlgcd'),k=j+'|'+ck+'|'+!!mbO();if(l._k!==k){l._k=k;const o=mbO();l._L=o?o.cartoesDe(r,j,ck):[];if(!l._L.length){const c=conns(r)[j];l._L=[{n:'Electroverse',p:r[14]?c.p:null,fee:c.fee,mn:c.mn}]}
    l.innerHTML=l._L.map((x,i)=>`<option value="${i}">${esc(x.n)}${x.p!=null?' · '+eur(x.p)+'/kWh':''}</option>`).join('')}
  const x=l._L[+l.value]||l._L[0];return {...conns(r)[j],p:x.p,fee:x.fee,mn:x.mn}}
function regCalc(box){const r=rDe(box,box.dataset.k);if(!r)return null;const ck=box.querySelector('.xlgcar').value,c=regCart(box,r,+box.querySelector('.xlgf').value,ck),kwh=nf(box.querySelector('.xlgk').value),mn=nf(box.querySelector('.xlgmn').value);
  const x=regCusto(c,kwh,ck,mn),v=box.querySelector('.xlgv');
  v.innerHTML=!kwh?'<small>Escreve os kWh: o custo aparece aqui.</small>':x?`Custo: <b>${eur(x.tot)}</b> <small>(${kwh.toLocaleString('pt-PT')} kWh × ${eur(c.p,3)}${c.fee?' + ativação '+eur(c.fee):''}${c.mn?' + ~'+Math.round(x.m)+' min × '+eur(c.mn,3):''})</small>`:'<small>Sem preço para esta ficha: escreve o custo em «Mais».</small>';
  return {r,c,ck,kwh,x}}
function regSave(box){const q=regCalc(box);if(!q)return;const {r,c,ck,kwh,x}=q,cm=nf(box.querySelector('.xlgc').value),km=nf(box.querySelector('.xlgkm').value);
  const cu=cm!=null?cm:x?x.tot:null;if(!kwh||kwh<=0||cu==null){toast(!kwh?'Escreve os kWh carregados.':'Escreve o custo em «Mais».');return}
  const s={d:box.querySelector('.xlgd').value||hojeL(),k:key(r),n:r[0],l:r[3],o:r[4],f:(c&&c.f||'')+(c&&c.kw?' '+c.kw+' kW':''),dc:c&&c.f?isDC(c):false,kwh,c:Math.round(cu*100)/100,car:ck};if(km)s.km=km;
  S.log.push(s);S.car=ck;S.log.sort((a,b)=>a.d<b.d?-1:1);sv();box.hidden=true;toast(`Carregamento registado (${CN[ck]}): ${kwh.toLocaleString('pt-PT')} kWh, ${eur(s.c)} (${eur(s.c/kwh,3)}/kWh).`);logFill()}
document.addEventListener('input',e=>{const b=e.target.closest&&e.target.closest('.xlg');if(b&&!e.target.classList.contains('xlgc'))regCalc(b)});
document.addEventListener('change',e=>{const b=e.target.closest&&e.target.closest('.xlg');if(b)regCalc(b)});
function logFill(){if(REC.length)recFill();if(typeof carFill==='function')try{carFill()}catch(e){}const el=$('xlgl');if(!el)return;const L_=S.log;$('xlgs').textContent=L_.length?`· ${L_.length} registos`:'';
  if(!L_.length){el.innerHTML='<p>Ainda sem registos. Abre um posto no mapa e toca em 🔌 Registar carregamento, ou regista um carregamento em casa aqui em cima.</p>';subs();return}
  const M=new Map();L_.forEach(s=>{const m=s.d.slice(0,7),ck=s.car||'?';if(!M.has(m))M.set(m,new Map());const G=M.get(m);if(!G.has(ck))G.set(ck,{nf:0,kf:0,cf:0,h:0,nc:0,kc:0,cc:0,b:0,ns:0,ks:0});const o=G.get(ck);
    o.b+=bat(s);if(s.solar){o.ns++;o.ks+=s.kwh}else if(s.casa){o.nc++;o.kc+=s.kwh;o.cc+=s.c}else{o.nf++;o.kf+=s.kwh;o.cf+=s.c;o.h+=emCasa(s)}});
  const mes=m=>new Date(m+'-01T12:00').toLocaleDateString('pt-PT',{month:'long',year:'numeric'}),k1=v=>v.toLocaleString('pt-PT',{maximumFractionDigits:1});
  const sg=v=>v>=0?`<b class="xmenos">+${eur(v)}</b>`:`<b class="xmais">−${eur(-v)}</b>`,F=S.fuel;
  // consumo real por carro
  const hc=sec('cons','Consumo real',['kia','ford'].map(ck=>[ck,consumo(ck)]).filter(([,c])=>c.cb).map(([ck,c])=>`${esc(CN[ck])} ${c.cb.toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh`).join(' · ')||(consumo('kia').inc||consumo('ford').inc?'faltam carregamentos':'faltam os km'),'<div class="xcons">'+['kia','ford'].concat(L_.some(s=>s.car==='out')?['out']:[]).map(ck=>{const c=consumo(ck),nm=esc(XV[ck].n.replace(/ \(.*/,''));
    if(c.inc)return `<p><b>${nm}:</b> <small>faltam carregamentos para saber o consumo real. Uso o normal deste carro: ${String(CSD[ck]).replace('.',',')} kWh/100 km.</small></p>`;if(!c.cb)return `<p><b>${nm}:</b> <small>ainda sem quilómetros. Escreve os km em Carro › Km. Até lá uso ${String(CSD[ck]).replace('.',',')} kWh/100 km.</small></p>`;
    const n=x=>x.toLocaleString('pt-PT',{maximumFractionDigits:1});
    return `<p><b>${nm}:</b> ${n(c.cb)} kWh/100 km na bateria <small>(${n(c.cw)} com as perdas do carregamento)</small> · autonomia real ≈ <b>${Math.round(c.aut)} km</b> com ${XV[ck].kwh} kWh <small>· ${k1(c.km)} km${c.mes?' (km por mês)':''}, ${c.n} ${c.n===1?'carregamento':'carregamentos'}</small><br>💶 Custo real: <b>${eur(c.ek*100)}/100 km</b> <small>(casa, solar e postos juntos)</small> · em ${FN[F.t]}: ${eur(flOf(ck)*fpM(hojeD().slice(0,7)))}/100 km <button type="button" class="cl xcu" data-ck="${ck}">Usar nas rotas</button></p>`}).join('')+
    '<small>Para ser certo, regista todos os carregamentos (também os de casa). Escreve os km de cada mês em Carro › Km.</small>'+'</div>');
  let h=`<div data-s="ana">${prevHtml()+anoHtml()+vazHtml()+ondeHtml()+hc+esHtml()+solHtml()}</div><div data-s="mes">${mesHtml()}`;
  let mm='';h+=gasHtml()+mesDet();{const h0_=h;h=`<details class="xaj"><summary>O que é a poupança fora de casa?</summary><p><small>É o que pagarias pela mesma energia em casa (preço de casa de cada carro, com as perdas da tomada; Mais › Preços) menos o que pagaste fora. Positivo: ficou mais barato fora. Negativo: teria sido mais barato em casa. No último dia do mês recebes o resumo no telemóvel.</small></p></details>
<details class="xaj" id="xfuc" ${FUC?'open':''}><summary>⛽ Mudar a comparação com ${FN[F.t]} (preço e consumo)</summary><p class="xlgh xfuel">⛽ Comparar com <select id="xfut"><option value="g" ${F.t==='g'?'selected':''}>gasolina</option><option value="d" ${F.t==='d'?'selected':''}>gasóleo</option></select> a <input type="number" id="xfup" min="0.5" max="4" step="0.001" inputmode="decimal" style="width:6.5em" value="${F.px||''}" placeholder="média"> €/L, carro a combustível equivalente ${['kia','ford'].map(c=>`${c==='kia'?'ao':'e ao'} ${esc(CN[c])}: <input type="number" class="xful" data-c="${c}" min="2" max="20" step="0.1" inputmode="decimal" aria-label="L/100 km, ${esc(CN[c])}" value="${flOf(c)}">`).join(' ')} L/100 km<br><small>${CBT}</small></p></details>`;
  [...M].sort((a,b)=>a[0]<b[0]?1:-1).forEach(([m,G],mi)=>{const h0=h;h='';let tk=0,tc=0,tf=0,tg=0;
    [...G].sort((a,b)=>a[0]<b[0]?-1:1).forEach(([ck,o])=>{const car=XV[ck];h+=`<div class="xrc"><b>🚗 ${car?esc(car.n.replace(/ \(.*/,'')):'Sem carro indicado <small>(edita com ✏️)</small>'}</b>`;
      if(o.nf)h+=`<div>🔌 <b>Fora de casa:</b> ${o.nf} ${o.nf===1?'carregamento':'carregamentos'} · ${k1(o.kf)} kWh · pagaste <b>${eur(o.cf)}</b> (${eur(o.cf/o.kf,3)}/kWh). Em casa pagarias ${eur(o.h)}.</div><div class="xrp">Poupança fora de casa: ${sg(o.h-o.cf)}</div>`;
      if(o.nc)h+=`<div>🏠 <b>Em casa:</b> ${o.nc} ${o.nc===1?'carregamento':'carregamentos'} · ${k1(o.kc)} kWh · pagaste <b>${eur(o.cc)}</b></div>`;
      if(o.ns)h+=`<div>☀️ <b>Solar:</b> ${o.ns} ${o.ns===1?'carregamento':'carregamentos'} · ${k1(o.ks)} kWh · 0 € → poupaste ${sg(o.ks*hpOf(ck))} <small>(ao preço de casa)</small></div>`;
      const kx=car&&kmMes(ck)[m],kr=kx?kx.km:null,km=kr||o.b/consUse(car?ck:carK())*100,fu=km*flOf(car?ck:carK())/100*fpM(m),pg=o.cf+o.cc,fx=car?falta(ck,m):null,fa=fx?fx.e:0;tg+=fa;tk+=o.kf+o.kc+o.ks;tc+=pg;tf+=fu;
      if(car)h+=`<div class="xkmr">📏 Km feitos neste mês: <input type="number" class="xkmi" data-c="${ck}" data-m="${m}" min="0" step="1" inputmode="numeric" value="${kx&&!kx.lido?kr:''}" placeholder="${kr||'km'}"> ${kr?`<small>${kx.lido?'(lidos no conta-quilómetros dos carregamentos) ':''}· ${fa?`faltam carregamentos (~${eur(fa)} estimados)`:`${(o.b/kr*100).toLocaleString('pt-PT',{maximumFractionDigits:1})} kWh/100 km · ${eur(pg/kr*100)}/100 km`}</small>`:''}</div>`;
      h+=`<div>⛽ ${kr?'Os ':'Os ~'}${Math.round(km)} km em ${FN[F.t]} custariam ${eur(fu)} → ${sg(fu-pg-fa)}</div></div>`});
    const ab=LGR.get(m);
    h=h0+`<details class="xrm" data-rm="${m}" ${ab?'open':''}><summary><b class="xrt">${mes(m).replace(/^./,c=>c.toUpperCase())}</b> <span>${k1(tk)} kWh · <b>${eur(tc)}</b> · vs ${FN[F.t]} ${sg(tf-tc-tg)}${tg?' <small>(estimado)</small>':''}</span></summary>${h}</details>`});
  mm=h;h=h0_+sec('mm','Todos os meses',`${M.size} ${M.size===1?'mês':'meses'}`,mm)}
  h+='</div><div data-s="reg">';const LK=[['t','Todos'],['c','Casa'],['f','Postos'],['s','Solar']],lok=s=>LGF==='t'||LGF===(s.solar?'s':s.casa?'c':'f');h+=`<p class="xlf" role="group" aria-label="Mostrar">${LK.map(([k,n])=>`<button type="button" data-lf="${k}" aria-pressed="${k===LGF}">${n}</button>`).join('')}</p>`;
  const G=new Map();L_.forEach((s,i)=>{if(!lok(s))return;const m=s.d.slice(0,7);if(!G.has(m))G.set(m,[]);G.get(m).push(i)});
  const ms=[...G.keys()].sort().reverse();if(!ms.length)h+='<p><small>Nada para mostrar com este filtro.</small></p>';
  ms.forEach((m,mi)=>{const ix=G.get(m).slice().reverse(),kk=ix.reduce((a,i)=>a+L_[i].kwh,0),cc=ix.reduce((a,i)=>a+L_[i].c,0);
    const ab=LGO.has(m)?LGO.get(m):mi===0;
    h+=`<details class="xlgm" data-m="${m}" ${ab?'open':''}><summary><span><b>${mes(m).replace(/^./,c=>c.toUpperCase())}</b><small>${ix.length} ${ix.length===1?'carregamento':'carregamentos'} · ${k1(kk)} kWh</small></span><b>${eur(cc)}</b></summary><ul class="xlgu">`+
      ix.map(i=>{const s=L_[i];if(i===LGE)return `<li class="xlge" data-i="${i}"><label>Data <input type="datetime-local" class="xe-d" value="${esc(s.d)}"></label>
<label>Posto <input type="text" class="xe-n" value="${esc(s.casa?'Casa':s.n)}"></label><label>Ficha <input type="text" class="xe-f" value="${esc(s.f||'')}"></label>
<label>kWh <input type="number" class="xe-k" min="0" step="0.01" inputmode="decimal" value="${s.kwh}"></label><label>Custo € <input type="number" class="xe-c" min="0" step="0.01" inputmode="decimal" value="${s.c}"></label>
<label>Carro ${carSel('xe-car',s.car||'')}</label><label>km <input type="number" class="xe-km" min="0" step="1" inputmode="numeric" value="${s.km??''}" placeholder="—"></label><label class="ck"><input type="checkbox" class="xe-h" ${s.casa?'checked':''}> Em casa</label><span><button type="button" class="go" data-sv="${i}">Guardar</button> <button type="button" class="cl" data-cx="1">Cancelar</button> <button type="button" class="cl" data-del="${i}">Apagar</button></span></li>`;
        return `<li><button type="button" class="xrw" data-ed="${i}" title="Editar ou apagar"><span><b>${esc(s.solar?'Solar':s.casa?'Casa':s.n)}</b><small>${esc(s.d.slice(8,10)+'/'+s.d.slice(5,7)+' '+s.d.slice(11,16))} · ${s.car?esc(CN[s.car]||s.car):'carro?'}${s.l?' · '+esc(s.l):''}</small></span><span><b>${eur(s.c)}</b><small>${s.kwh.toLocaleString('pt-PT')} kWh</small></span></button></li>`}).join('')+'</ul></details>';
    if(mi===2&&ms.length>3)h+=`<details class="xsec" data-sk="ant" ${SECO.get('ant')?'open':''}><summary><span>Meses anteriores</span><em>${ms.length-3}</em></summary><div class="xsb">`;
    if(mi===ms.length-1&&ms.length>3)h+='</div></details>'});
  el.innerHTML=h+'</div>';subs()}
// separadores dentro de Carregamentos e de Carro: lembra o último de cada um
const SUB={};
function subs(){document.querySelectorAll('.xsub[data-p]').forEach(b=>{const p=b.dataset.p,B=[...b.querySelectorAll('button')];if(!SUB[p]){let v=null;try{v=sessionStorage.getItem('ev-sub-'+p)}catch(e){}SUB[p]=B.some(x=>x.dataset.t===v)?v:B[0].dataset.t}
  B.forEach(x=>x.setAttribute('aria-pressed',x.dataset.t===SUB[p]));$(p).querySelectorAll('[data-s]').forEach(x=>x.hidden=x.dataset.s!==SUB[p])})}
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('.xsub[data-p] button');if(!b)return;const p=b.parentNode.dataset.p;SUB[p]=b.dataset.t;try{sessionStorage.setItem('ev-sub-'+p,b.dataset.t)}catch(_){}subs();if(b.parentNode.getBoundingClientRect().top<60)b.parentNode.scrollIntoView({block:'start'})});
let FUC=false;const LGR=new Map();document.addEventListener('toggle',e=>{const d=e.target;if(d.id==='xfuc')FUC=d.open;if(d.dataset&&d.dataset.rm)LGR.set(d.dataset.rm,d.open)},true);
let LGE=-1,LGF='t';const LGO=new Map();
function logCsv(){const q=v=>{v=String(v??'');return /[;"\n]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v};
  return 'data;posto;localidade;operador;ficha;kwh;custo;casa;carro;km;solar\n'+S.log.map(s=>[s.d,s.casa?'Casa':s.n,s.l||'',s.o||'',s.f||'',String(s.kwh).replace('.',','),String(s.c).replace('.',','),s.casa?1:0,s.car||'',s.km||'',s.solar?1:''].map(q).join(';')).join('\n')+'\n'}
function logImport(t){const ls=t.replace(/^\uFEFF/,'').split(/\r?\n/).slice(1).filter(Boolean).map(csvl);let n=0;
  const have=new Set(S.log.map(s=>s.d+'|'+s.n+'|'+s.kwh));
  ls.forEach(c=>{const kwh=nf(c[5]),cu=nf(c[6]);if(!c[0]||!kwh||cu==null)return;const casa=c[7]==='1';const s={d:c[0],n:casa?'Casa':c[1],l:c[2],o:c[3],f:c[4],kwh,c:cu,casa};{const ck=(c[8]||'').trim().toLowerCase();if(XV[ck])s.car=ck;else if(/kia/.test(ck))s.car='kia';else if(/ford/.test(ck))s.car='ford';const km=nf(c[9]);if(km)s.km=km;if(c[10]==='1'){s.solar=true;s.c=0}}
    const r=[...KM.values()].find(r=>r[0]===c[1]&&r[3]===c[2]);if(r)s.k=key(r);s.dc=/CCS|CHAdeMO|DC/.test(c[4]||'');if(have.has(s.d+'|'+s.n+'|'+s.kwh))return;S.log.push(s);n++});
  S.log.sort((a,b)=>a.d<b.d?-1:1);sv();logFill();return n}
// ---- modo carro: todos os postos por perto que servem no carro (os filtros do mapa não contam); 3 em grande e os outros em linhas
const MC={on:false,w:null,lk:null,t:0,last:null,o:'p',R:25,n:10,ab:new Set()};
try{const m=JSON.parse(localStorage.getItem('ev-mc')||'{}');if(m.o==='d')MC.o='d';if([10,25,50].includes(m.R))MC.R=m.R}catch(e){}
function mcPick(){if(!ME)return [];
  const L=[];P.forEach((r,i)=>{if(r[16]==='O')return;const d=dist(r);if(d>MC.R||ep(r)==null||!uso(r))return;const b=custo(r,i);if(b)L.push({r,i,d,b})});
  return L.sort((a,b)=>MC.o==='d'?a.d-b.d:a.b.s.tot-b.b.s.tot||a.d-b.d)}
const mcPr=x=>{const n=NIV(x.r);return `<b style="background:${COR[n]};color:${n==='m'||n==='s'?'#1d1500':'#fff'}">${eur(ep(x.r))}<small>/kWh</small></b>`};
function mcCard(x){return `<div class="xmcc" data-k="${x.i}"><div class="xmcn">${opB(x.r[4])}<div><b>${esc(x.r[0])}</b><small>${fk(x.d)} · ${esc(x.r[3])} · ${esc(x.r[4])}</small></div></div>
<div class="xmci">${mcPr(x)}${estE(x.r)}<span class="xmct"><b>≈ ${eur(x.b.s.tot)}</b><small>a carga${cdT(x.b.c)}</small></span></div>
<div class="xmcg"><button type="button" class="xmna" data-nav-i="${x.i}">Navegar aqui</button><a href="https://www.google.com/maps/dir/?api=1&destination=${x.r[12]},${x.r[13]}" target="_blank" rel="noopener">Google Maps</a>${wzA(x.r[12],x.r[13])}</div></div>`}
function mcLin(x){return `<button type="button" class="xmcr" data-k="${x.i}" data-mc-a="${x.i}">${opB(x.r[4])}<span class="xmcq"><b>${esc(x.r[0])}</b><small>${fk(x.d)} · ${esc(x.r[3])}</small>${estE(x.r)}</span><span class="xmct">${mcPr(x)}<small>≈ ${eur(x.b.s.tot)}${cdT(x.b.c)}</small></span></button>`}
function mcDraw(){if(!MC.on)return;const box=$('xmcl');
  const bt=(k,v,t,on)=>`<button type="button" data-mc-${k}="${v}" aria-pressed="${on}">${t}</button>`;
  const op=`<div class="xmcf"><div role="group" aria-label="Ordenar">${bt('o','p','Mais baratos',MC.o==='p')}${bt('o','d','Mais perto',MC.o==='d')}</div><div role="group" aria-label="Distância máxima">${[10,25,50].map(k=>bt('r',k,k+' km',MC.R===k)).join('')}</div></div>`;
  if(!ME){box.innerHTML='<p class="xmcm">A obter a tua localização…</p>';return}
  const L=mcPick(),V=L.slice(0,3+MC.n),rs=L.length-V.length;
  $('xmcs').textContent=`${L.length} ${L.length===1?'posto':'postos'} até ${MC.R} km. Custo da carga de ${S.sa} a ${S.sb} %`;
  box.innerHTML=op+(L.length?V.map((x,k)=>k<3||MC.ab.has(x.i)?mcCard(x):mcLin(x)).join('')+(rs>0?`<button type="button" class="xmcv" data-mc-n="1">Mostrar mais ${Math.min(10,rs)}</button>`:''):`<p class="xmcm">Nenhum posto a funcionar até ${MC.R} km. Escolhe uma distância maior.</p>`);
  if(location.protocol==='https:')for(let k=0;k<V.length;k+=12){const B=V.slice(k,k+12);fetch('/estado?p='+B.map(x=>x.r[12]+','+x.r[13]).join(';')).then(x=>x.ok?x.json():[]).then(j=>{
    B.forEach((x,q)=>{const el=box.querySelector(`[data-k="${x.i}"] .xpe`);if(el)estP(el,j[q])})}).catch(()=>{})}}
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('#xmcl button');if(!b)return;const d=b.dataset;
  if(d.mcO)MC.o=d.mcO;else if(d.mcR)MC.R=+d.mcR;else if(d.mcN)MC.n+=10;else if(d.mcA)MC.ab.add(+d.mcA);else return;
  if(d.mcO||d.mcR){MC.n=10;MC.ab.clear();try{localStorage.setItem('ev-mc',JSON.stringify({o:MC.o,R:MC.R}))}catch(_){}}mcDraw()});
function mcOpen(){MC.on=true;$('xmc').hidden=false;document.body.classList.add('xmcon');mcDraw();
  if(navigator.geolocation)MC.w=navigator.geolocation.watchPosition(p=>{const n={lat:p.coords.latitude,lon:p.coords.longitude,acc:p.coords.accuracy};
    const mv=!MC.last||hav(MC.last.lat,MC.last.lon,n.lat,n.lon)>0.5;ME=n;if(mv||Date.now()-MC.t>60000){MC.last=n;MC.t=Date.now();drawMe();mcDraw()}},
    ()=>{$('xmcl').innerHTML='<p class="xmcm">Sem acesso à localização. Ativa-a para este site.</p>'},{enableHighAccuracy:true,maximumAge:15000,timeout:20000});
  try{navigator.wakeLock&&navigator.wakeLock.request('screen').then(l=>MC.lk=l).catch(()=>{})}catch(e){}}
function mcClose(){MC.on=false;$('xmc').hidden=true;document.body.classList.remove('xmcon');if(MC.w!=null)navigator.geolocation.clearWatch(MC.w);MC.w=null;if(MC.lk){MC.lk.release().catch(()=>{});MC.lk=null}st.shown=60;render()}
document.addEventListener('visibilitychange',()=>{if(MC.on&&document.visibilityState==='visible'&&navigator.wakeLock)navigator.wakeLock.request('screen').then(l=>MC.lk=l).catch(()=>{})});
// ---- guardar no site (Cloudflare KV, função /dados) com um código pessoal: o mesmo em todos os aparelhos
const SYF=['fav','al','log','rts','hp','hk','loss','car','sa','sb','pm','tv','ref','fuel','die','aq','cons','nb','wb','schm','schcar','reccar','hpc','hkc','sol','kmm','soh','cah','cel','celv','dia','dt','mt','mf','desde','lmax','vl','bh','oc','ixc','lzg'];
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
  CT='';favSync();rtFill();if(XV[S.car])$('xcar').value=S.car;$('xsa').value=S.sa;$('xsb').value=S.sb;$('xpm').value=S.pm;$('xrff').checked=!!S.rf;$('xtv').value=S.tv;cfgFill();alFill();logFill();render()}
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
// ---- «Atualizar agora»: pede ao GitHub (função /atualizar) os preços em modo rápido ou o estado, com o código pessoal
const ATU={t:0,m:'',id:0,ini:0};
const atuCod=()=>{let c=SY.c;try{c=localStorage.getItem('ev-cod')||c}catch(e){}return c||''};
function atuIni(pC){const d=document.createElement('div');d.className='xg xat';d.innerHTML=`<div class="xgt">Última atualização</div><dl id="xatd"></dl><p class="xatn">Sozinho, o site relê todos os preços uma vez por dia e o estado de 3 em 3 horas.</p><div class="xgt">Atualizar agora</div><div class="xatb"><button type="button" data-atu="rapido"><b>Preços</b><small>favoritos e até 0,20 €, 6 a 9 min</small></button><button type="button" data-atu="estado"><b>Estado</b><small>livres, ocupados e avariados, 1 a 3 min</small></button></div><p class="xatn xatv">No fim dos preços, recebes um aviso no telemóvel com o que mudou.</p>
<form id="xatf" hidden><label for="xatc">O teu código (só uma vez neste aparelho)</label><span><input type="password" id="xatc" autocomplete="off"><button type="submit">Continuar</button></span></form><p id="xatm" role="status" hidden></p>`;pC.prepend(d);datasVe();
  d.querySelectorAll('[data-atu]').forEach(b=>b.addEventListener('click',()=>{ATU.m=b.dataset.atu;atuPede()}));
  $('xatf').addEventListener('submit',e=>{e.preventDefault();const c=$('xatc').value.trim();if(c.length<8){atuMsg('O código tem pelo menos 8 caracteres.');return}try{localStorage.setItem('ev-cod',c)}catch(_){}$('xatf').hidden=true;$('xatc').value='';atuPede(c)});
  $('xatm').addEventListener('click',e=>{if(e.target.closest('button'))location.reload()})}
const atuMsg=(t,b)=>{const m=$('xatm');m.hidden=!t;m.textContent=t;if(b)m.insertAdjacentHTML('beforeend',' <button type="button">Ver os dados novos</button>')};
const atuPar=x=>document.querySelectorAll('[data-atu]').forEach(b=>b.disabled=x);
const atuNome=m=>m==='rapido'?'Os preços':m==='estado'?'O estado':m==='precos'?'A recolha completa de preços':'Uma atualização';
async function atuPede(c){c=c||atuCod();if(!c){$('xatf').hidden=false;$('xatc').focus();atuMsg('');return}atuPar(true);atuMsg('A pedir…');
  try{const r=await fetch('atualizar',{method:'POST',headers:{'X-Codigo':c,'Content-Type':'application/json'},body:JSON.stringify({modo:ATU.m})}),j=await r.json();
    if(r.status===401){try{localStorage.removeItem('ev-cod')}catch(_){}atuPar(false);$('xatf').hidden=false;$('xatc').focus();atuMsg(j.erro);return}
    if(r.status===409){ATU.id=j.corrida.id;ATU.ini=0;atuMsg(`${atuNome(j.corrida.modo)} já ${j.corrida.modo==='rapido'?'estão':'está'} a atualizar desde as ${hmD(j.corrida.inicio)}. Espera que acabe.`);atuVe(20000);return}
    if(!r.ok){atuPar(false);atuMsg(j.erro||'Não consegui pedir a atualização.');return}
    ATU.id=0;ATU.ini=Date.now();atuMsg('Pedido feito. A começar…');atuVe(8000)}
  catch(e){atuPar(false);atuMsg('Sem ligação ao site. Tenta outra vez.')}}
const hmD=d=>new Date(d).toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'});
function atuVe(ms){clearTimeout(ATU.t);ATU.t=setTimeout(async()=>{
  try{const j=await fetch('atualizar',{cache:'no-store'}).then(r=>r.json()),c=j.corrida;
    const meu=c&&(ATU.id?c.id===ATU.id:Date.parse(c.inicio)>ATU.ini-60000);
    if(meu){ATU.id=c.id;if(!c.ativa){atuPar(false);atuMsg(c.bem?`Pronto às ${hmD(c.fim)}.`:'A atualização falhou. Os dados anteriores continuam.',c.bem);return}atuMsg(`A atualizar desde as ${hmD(c.inicio)}. Podes sair desta página.`)}
    else if(ATU.ini&&Date.now()-ATU.ini>180000){atuPar(false);atuMsg('O GitHub ainda não começou. Tenta outra vez daqui a pouco.');return}}catch(e){}
  atuVe(20000)},ms)}
// ---- arrumação em menus: uma barra com botões; cada um abre um painel (um de cada vez)
function layout(){
  if($('xnav'))return;
  const f=$('f');if(!f)return;
  const q=s=>f.querySelector(s),par=el=>el&&el.closest('label')||el;
  const grp=(t,els)=>{const d=document.createElement('div');d.className='xg';d.innerHTML=`<div class="xgt">${t}</div><div class="xgb"></div>`;els.filter(Boolean).forEach(e=>d.lastChild.appendChild(e));return d};
  const area=document.createElement('div');area.id='xarea';area.className='xarea';f.before(area);
  const E={};['es','na','subpd','subio','ch','hd','xop','xcfp','xord','xfav','loc','mx','xinst','rt','xal','mud','xlgp','xcarp','xsyp'].forEach(k=>E[k]=$(k));
  const chips=[...f.querySelectorAll('.chip[data-c]')];
  const mx=E.mx&&E.mx.closest('.rg'),pre=q('.pre');
  const pF=document.createElement('div');pF.className='xpanel';pF.id='xp-f';pF.hidden=true;
  const dob=(id,t,els)=>{const d=document.createElement('details');d.className='xsec';d.id=id;d.innerHTML=`<summary><span>${t}</span><em></em></summary><div class="xsb"></div>`;d.lastChild.append(...els.filter(Boolean));return d};
  pF.append(grp('Localidade',[E.loc]),grp('Preço máximo',[mx,pre]),grp('Potência',[q('.xk')]),dob('xfm','Mais filtros',[grp('Tipo de preço',chips),grp('Operadores',[E.xop]),
    grp('Estado e taxas',[par(E.es),par(E.na)]),grp('Assinaturas',[par(E.subpd),par(E.subio)]),grp('Mudanças de preço',[par(E.ch),E.hd])]));
  const pC=document.createElement('div');pC.className='xpanel';pC.id='xp-c';pC.hidden=true;
  pC.append(grp('Carro e carga',[q('.xcf')]),grp('Em casa',[E.xcfp]));
  {const b=[...E.xcfp.querySelectorAll('.xopp>*')],i=b.findIndex(x=>x.querySelector('#xlcn'));b.slice(0,2).forEach(x=>x.hidden=true);if(i>0)E.xcfp.querySelector('.xopp').append(dob('xpf','Perdas no carregamento',b.slice(i)))}
  E.xcfp.open=true;E.xcfp.querySelector('summary').hidden=true;E.xcfp.classList.add('xin');
  // barra rápida: localidade, ordenar, favoritos
  const quick=document.createElement('div');quick.className='xq';const bs=document.createElement('div');bs.className='xsrch';bs.innerHTML='<input type="search" id="xsq" placeholder="🔎 Procurar posto ou morada" aria-label="Procurar posto por nome ou morada" autocomplete="off"><div id="xsr" class="xsr" hidden role="listbox"></div>';quick.append(bs,par(E.xord),E.xfav);
  {const tm=$('tm');if(tm&&!$('xaa')){const b=document.createElement('button');b.type='button';b.id='xaa';b.className=tm.className;b.title='Letra maior';b.setAttribute('aria-pressed',document.documentElement.dataset.letra==='g');b.textContent='A+';b.addEventListener('click',()=>{const g=document.documentElement.dataset.letra!=='g';document.documentElement.dataset.letra=g?'g':'';b.setAttribute('aria-pressed',g);try{localStorage.setItem('ev-letra',g?'g':'')}catch(e){}});tm.after(b)}const ap=$('xasp');if(ap)ap.append(tm,$('xaa'),...(E.xinst?[E.xinst]:[]))}
  // menus
  const M=[['f','🔎 Filtros',pF],['c','⚡ Preços',pC],['rt','🧭 Rota',E.rt],['xal','⭐ Avisos',E.xal],['mud','🔔 Mudanças',E.mud],['xlgp','📒 Carregamentos',E.xlgp],['xcarp','🚗 Carro',E.xcarp],['xsyp','☁️ Definições',E.xsyp]].filter(m=>m[2]);
  const ic=d=>`<svg viewBox="0 0 24 24" aria-hidden="true">${d.split('|').map(x=>`<path d="${x}"/>`).join('')}</svg>`;
  const IC={mapa:'M9 4 4 6v14l5-2 6 2 5-2V4l-5 2z|M9 4v14|M15 6v14',mais:'M4 7h16|M4 12h16|M4 17h16',vol:'M12 3a9 9 0 1 0 .01 0|M12 10a2 2 0 1 0 .01 0|M3.500 11h6.500|M14 11h6.500|M12 14v7',f:'M4 7h10|M18 7h2|M16 5v4|M4 17h2|M10 17h10|M8 15v4',c:'M13 3 5 14h6l-1 7 8-11h-6z',rt:'M6 19a2 2 0 1 0 0-.01|M18 5a2 2 0 1 0 0 .01|M8 19h7a4 4 0 0 0 0-8H9a3 3 0 0 1 0-6h7',xal:'M12 3.500l2.600 5.400 5.900.800-4.300 4.100 1 5.900-5.200-2.800-5.200 2.800 1-5.900-4.300-4.100 5.900-.800z',mud:'M6 16V11a6 6 0 0 1 12 0v5l1.500 2h-15z|M10 21h4',xlgp:'M5 21V5a2 2 0 0 1 2-2h5a2 2 0 0 1 2 2v16|M3 21h13|M14 11h2a2 2 0 0 1 2 2v3a1.500 1.500 0 0 0 3 0V9l-3-3|M10 7l-2 4h3l-2 4',xcarp:'M4 16v-4l2-5a2 2 0 0 1 2-1h8a2 2 0 0 1 2 1l2 5v4z|M4 12h16|M6 16v2|M18 16v2|M7.500 14h.01|M16.500 14h.01',xsyp:'M7 18a4 4 0 0 1-.500-8 6 6 0 0 1 11.300 1.500A3.300 3.300 0 0 1 17.500 18z|M12 16v-5|M10 13l2-2 2 2',
    reg:'M8 6h12|M8 12h12|M8 18h12|M4 6h.01|M4 12h.01|M4 18h.01',mes:'M4 6h16v14H4z|M4 10h16|M8 3v4|M16 3v4',ana:'M4 20h16|M7 16v-5|M12 16V6|M17 16v-8',imp:'M4 19V6h6l2 2h8v11z',cus:'M17 7a6 6 0 1 0 0 10|M4 10.500h9|M4 13.500h9',km:'M4 18a8 8 0 1 1 16 0|M12 17l4-6',pou:'M12 20v-8|M12 14c-5 0-7-3-7-7 5 0 7 3 7 7z|M12 12c0-4 2-6 7-6 0 4-2 7-7 7',man:'M14.500 6.500a4 4 0 0 0-5 5L4 17l3 3 5.500-5.500a4 4 0 0 0 5-5L15 12l-3-3z'};
  document.querySelectorAll('.xsub button').forEach(b=>{const i=b.querySelector('i');if(i&&IC[b.dataset.t])i.innerHTML=ic(IC[b.dataset.t])});
  const nav=document.createElement('nav');nav.id='xnav';nav.className='xnav';nav.setAttribute('aria-label','Menus');
  const GM=['c','xal','mud','xsyp'],nm=k=>M.find(m=>m[0]===k)[1].split(' ').slice(1).join(' '),bt=(at,i,n,x)=>`<button type="button" ${at} aria-expanded="false"><i>${ic(IC[i])}</i> ${n}${x||''}</button>`,tem=k=>M.some(m=>m[0]===k);
  nav.innerHTML=bt('data-v="mapa"','mapa','Mapa')+['rt','xlgp','xcarp'].filter(tem).map(k=>bt(`data-m="${k}"`,k,nm(k))).join('')+bt('data-v="mais"','mais','Mais');
  const n2=document.createElement('div');n2.id='xn2';n2.className='xsub';n2.hidden=true;n2.setAttribute('role','group');n2.setAttribute('aria-label','Mais');n2.innerHTML=GM.filter(tem).map(k=>bt(`data-m="${k}"`,k,nm(k))).join('');
  const bf=document.createElement('button');bf.type='button';bf.className='xfb1';bf.dataset.m='f';bf.setAttribute('aria-expanded','false');bf.innerHTML=ic(IC.f)+' Filtros <span id="xfc" class="xbadge" hidden></span>';bs.after(bf);
  const hdr=document.querySelector('header'),mc=$('xmcb');
  if(hdr){hdr.append(nav);if(mc){mc.innerHTML=ic(IC.vol)+'<span>Modo carro</span>';mc.setAttribute('aria-label','Modo carro');hdr.append(mc)}const sb=hdr.querySelector('.sub'),cn=document.querySelector('.side .cnt');if(sb&&cn)cn.append(sb)}else area.before(nav);
  area.before(quick);area.prepend(n2);{const d=document.createElement('section');d.id='xpt';d.className='xpt';d.setAttribute('aria-label','Perto de ti');quick.after(d)}
  {const x=E.rt&&E.rt.querySelector('.rtf>.xrt');if(x){const d=document.createElement('details');d.className='xrmo';d.innerHTML='<summary>Mais opções e rotas guardadas</summary><div class="xrmg"></div>';x.before(d);d.lastChild.append(...['rvs','rdv','rbm','rbc','rcs'].map(k=>par($(k))).filter(Boolean));d.append(x)}}
  const nt=document.querySelector('body>.note');if(nt){const d=document.createElement('details');d.className='xnote';d.innerHTML='<summary>Como ler o mapa e os preços</summary>';nt.before(d);d.append(nt)}
  f.hidden=true;area.appendChild(f); // fica escondido (guarda os seletores antigos)
  M.forEach(([k,,el])=>{area.appendChild(el);if(el.tagName==='DETAILS'){el.classList.add('xin');const s=el.querySelector(':scope>summary');if(s)s.hidden=true;el.hidden=!el.open}else el.hidden=true});
  // vistas: mapa (com filtros), rota (painel + mapa) e páginas (sem mapa)
  let ultMais='c',ult=null;const de=document.documentElement;
  const show=k=>{M.forEach(([m,,el])=>{const on=m===k;if(el.tagName==='DETAILS'){if(el.open!==on)el.open=on;el.hidden=!on}else el.hidden=!on});
    const mais=GM.includes(k),v=!k||k==='f'?'mapa':k==='rt'?'rota':'pag';if(mais)ultMais=k;n2.hidden=!mais;de.dataset.menu=k||'';de.dataset.view=v;
    document.querySelectorAll('#xnav button,#xn2 button,.xfb1').forEach(b=>b.setAttribute('aria-expanded',b.dataset.m?b.dataset.m===k:b.dataset.v==='mais'?mais:v==='mapa'));
    if(v!==ult&&ult!==null||v==='pag')scrollTo(0,0);if(v!=='pag'&&ult!==v)setTimeout(()=>{try{map.invalidateSize()}catch(e){}},0);ult=v;
    try{sessionStorage.setItem('ev-menu',k||'')}catch(e){}};
  window.XMENU=show;window.XMAPA=()=>{if(de.dataset.view!=='mapa')show(null)};
  document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('#xnav button,#xn2 button,.xfb1');if(!b)return;const k=b.dataset.m;show(b.dataset.v==='mapa'?null:b.dataset.v==='mais'?ultMais:k==='f'&&b.getAttribute('aria-expanded')==='true'?null:k)});
  // pedidos para abrir um painel (ex.: link #mudancas ou o 📍 da rota)
  const ini=M.find(([,,el])=>el.tagName==='DETAILS'&&el.open);let k0=ini?ini[0]:null;
  if(/^#(mudancas|novos)$/.test(location.hash))k0='mud';else if(!k0){try{k0=sessionStorage.getItem('ev-menu')||null}catch(e){}if(k0==='f')k0=null}
  M.forEach(([k,,el])=>{if(el.tagName==='DETAILS')el.addEventListener('toggle',()=>{if(el.open&&el.hidden)show(k)})});
  show(k0&&M.some(m=>m[0]===k0)?k0:null);
  painelIni();atuIni(pC);
  document.addEventListener('click',fCount);document.addEventListener('change',fCount);fCount();
}
function fCount(){setTimeout(()=>{const b=$('xfc');if(!b)return;const n=filtN();
  b.hidden=!n;b.textContent=n},0)}
// ---- Waze: a ligação só aceita um destino (developers.google.com/waze/deeplinks)
const wz=(la,lo)=>`https://waze.com/ul?ll=${la}%2C${lo}&navigate=yes`,wzA=(la,lo,c,t)=>`<a class="${c||''}" href="${wz(la,lo)}" target="_blank" rel="noopener">${t||'Waze'}</a>`;
// ---- logótipo oficial do operador (cf/site/logos, os mesmos que a Electroverse mostra); sem logótipo, iniciais numa cor própria
const LOGO={"Atlante":"atlante","EDP Charge":"edp-charge","WOWPLUG":"wowplug","Sunenergy":"sunenergy","Galp Power":"galp-power","Powerdot":"powerdot","Repsol":"repsol","Iberdrola Clientes":"iberdrola-clientes","Neureifen":"neureifen","Factor Energia":"factor-energia","Remo Sustainable Mobility":"remo-sustainable-mobilit","Tesla":"tesla","PETROTERMICA ENERGIA, S.A.":"petrotermica-energia-s-a","Segma":"segma","Ecoinside":"ecoinside","uCharge":"ucharge","EVCE Power":"evce-power","Helexia":"helexia","Prio Energias":"prio-energias","Veimonte":"veimonte","Continente":"continente","Moeve (Cepsa)":"moeve-cepsa","Ez-Charg3":"ez-charg3","e-Plug":"e-plug","Luzigás":"luzigas","MEO Energia":"meo-energia","Cooperativa Elétrica de Vale d´Este (CEVE)":"cooperativa-eletrica-de","Capwatt Services":"capwatt-services","Iberdrola | bp pulse":"iberdrola-bp-pulse","Cargga Inteligente":"cargga-inteligente","Kilometer Low Cost (KLC)":"kilometer-low-cost-klc","Hexagonal Ocean":"hexagonal-ocean","Superfafe - Supermercados, Lda.":"superfafe-supermercados","eVaz Energy":"evaz-energy","Mobi.E":"mobi-e","Loulé Concelho Global, EM":"loule-concelho-global-em","EVIO - Electrical Mobility":"evio-electrical-mobility","Blue Charge":"blue-charge","High Green Power":"high-green-power","Emobtec":"emobtec","EMEL":"emel","Image 4 all":"image-4-all","Circuitos de Inovação":"circuitos-de-inovacao","Green Charge Portugal":"green-charge-portugal","Município de Santa Cruz":"municipio-de-santa-cruz","SOLX":"solx","Moon Power":"moon-power","EV Power":"ev-power","VISACASA":"visacasa","Gasfomento":"gasfomento","Zunder":"zunder","Superareosa Supermercados, Lda":"superareosa-supermercado","Ezu Energia":"ezu-energia","Acciona Recarga":"acciona-recarga","Gold Energy":"gold-energy","Alfa Energia":"alfa-energia","Bluint":"bluint","e-flow (DTE)":"e-flow-dte","IONITY":"ionity","Enable Mobility Solutions":"enable-mobility-solution","Instavolt":"instavolt","SodiBraga - Supermercados Lda":"sodibraga-supermercados","CME":"cme","Auchan":"auchan","Telpark":"telpark","Wattify":"wattify","Mobel":"mobel","Via Verde Transição":"via-verde-transicao","ChargePoint":"chargepoint","Morenergy":"morenergy","Cascais Próxima":"cascais-proxima","Allego":"allego","Wenea":"wenea","EMACOM":"emacom","Green Evolut, LDA":"evolut-green","iHome":"ihome","Silver Ridge - Asset Management":"silver-ridge","PACORP, LDA":"pa-group","Siva - Sociedade de Importação de Veículos Automóveis":"siva","Grcapp, Unipessoal Lda":"evaz-energy","Superguimerães":"superfafe-supermercados","Intervilapraia":"superfafe-supermercados","Distrifrio Supermercados, Lda":"superfafe-supermercados"};
const OPC={'Galp Power':['G',20,1],'EDP Charge':['EDP',352],'WOWPLUG':['W',275],'Powerdot':['PD',158],'Atlante':['A',205],'Continente':['C',0],'Repsol':['R',30,1],'Iberdrola | bp pulse':['bp',130],'Iberdrola Clientes':['I',100],'Tesla':['T',356],'Prio Energias':['P',195],'Mobi.E':['M',190],'IONITY':['IO',310]};
function opI(o){if(OPC[o])return OPC[o];const w=String(o||'?').replace(/[^\p{L}\p{N} ]/gu,' ').trim().split(/\s+/),t=(w.length>1?w[0][0]+w[1][0]:w[0].slice(0,2)).toUpperCase();let h=7;for(const c of String(o))h=(h*31+c.charCodeAt(0))%360;return [t,h]}
const opB=o=>LOGO[o]?`<span class="xol xolg" title="${esc(o)}" data-o="${esc(o)}"><img src="logos/${LOGO[o]}.webp" alt="" loading="lazy" decoding="async"></span>`:opX(o);
document.addEventListener('error',e=>{const b=e.target&&e.target.closest&&e.target.closest('.xolg');if(b)b.outerHTML=opX(b.dataset.o)},true);
function opX(o){const [t,h,v]=opI(o);return `<span class="xol${t.length>2?' xop3':''}${v?' xopv':''}" style="--h:${h}" title="${esc(o)}" aria-hidden="true">${esc(t)}</span>`}
const opP=r=>`<span class="xopp2">${opB(r[4])}<i style="background:${colorOf(r)}"></i></span>`;
// ---- estado junto ao preço: o da última leitura e, logo que chega, o de agora
const EST={A:['Livre','A'],C:['Ocupado','C'],O:['Fora de serviço','O'],U:['Sem estado','U']};
// link da Electroverse para o próprio posto: a app só o abre com extId (sem ele, abre só o mapa)
function evL(p,j){const el=p.getElement&&p.getElement(),a=el&&el.querySelector('a[href^="https://electroverse.com/map/"]');if(a&&j&&/^[0-9a-f-]{36}$/i.test(j.ext||''))a.href=a.href.split('?')[0]+'?extId='+j.ext}
const estE=r=>{const e=EST[r[16]];return e?`<span class="xpe" data-e="${e[1]}">${e[0]}<small>${esc(String(ESD).slice(-5))}</small></span>`:'<span class="xpe" data-e="U" hidden></span>'};
const estV=(el,j)=>{const p=el&&el.closest('.pp');if(p)estP(p.querySelector('.xpe'),j)};
const ES1={AVAILABLE:'A',CHARGING:'C',OUTOFORDER:'O',INOPERATIVE:'O'};
// j.estado (sem j.evses) = só o estado do posto inteiro no mapa da Electroverse, que às vezes vem atrasado
function estP(b,j){const e=j&&j.evses;if(!b||!e&&!(j&&j.estado))return;const k=!e?ES1[j.estado]||'U':e.AVAILABLE?'A':e.CHARGING?'C':e.OUTOFORDER?'O':'U',n=k==='A'&&e?e.AVAILABLE:0;
  b.hidden=false;b.dataset.e=k;b.innerHTML=(n>1?n+' livres':EST[k][0])+'<small>'+(e?evh(j)||'agora':'há pouco')+'</small>'}
// ---- estado ao vivo da ficha aberta: pede ao abrir, insiste se a Electroverse não responder e renova a cada minuto
let AV=0;
async function aoVivo(pp,el,n=0,v=++AV){const vale=()=>v===AV&&el.isConnected;if(!vale())return;
  if(document.hidden){setTimeout(()=>aoVivo(pp,el,n,v),5000);return}
  let j=null;try{const c=new AbortController(),t=setTimeout(()=>c.abort(),18000);try{const x=await fetch('/estado?p='+el.dataset.p,{cache:'no-store',signal:c.signal});if(x.ok)j=(await x.json())[0]}finally{clearTimeout(t)}}catch(e){}
  if(!vale())return;
  const hx=()=>new Date().toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'}),P0=el.closest('.pp');
  if(j&&(j.evses||j.estado)){evL(pp,j);const h=evh(j),tx=(j.evses?Object.entries(j.evses).map(([k,q])=>q+' '+(k==='AVAILABLE'&&q===1?'livre':LIVE[k]||k)).join(', '):EST[ES1[j.estado]||'U'][0].toLowerCase());el._h=h||hx();
    el.innerHTML=(h?'Estado das '+h+', da MOBI.E (este posto não está na Electroverse): <b>':j.evses?'Agora: <b>':'A Electroverse não deu o estado de cada tomada. No mapa dela, o posto está: <b>')+tx+'</b>';
    {const l=P0&&[...P0.querySelectorAll('.xsb>table tr')].find(l=>l.cells[0].textContent.startsWith('Estado ('));if(l){l.cells[0].textContent='Estado ('+el._h+')';l.cells[1].textContent=tx}}
    vivo(el,j);setTimeout(()=>aoVivo(pp,el,0,v),j.evses?60000:15000);return}
  if(n<2){el.textContent='Estado ao vivo: sem resposta, a tentar outra vez…';setTimeout(()=>aoVivo(pp,el,n+1,v),[3000,8000][n]);return}
  {const b=P0&&P0.querySelector('.xpe small');if(b&&el._h)b.textContent=el._h}
  el.innerHTML='Não consegui ler o estado ao vivo. O que vês é da última leitura ('+esc(el._h||ESD)+'). <button type="button" class="xlvr">Tentar outra vez</button>';el.querySelector('button').onclick=()=>{el.textContent='Estado ao vivo: a consultar…';aoVivo(pp,el)}}
map.on('popupopen',e=>{const el=e.popup.getElement()&&e.popup.getElement().querySelector('.lv');if(!el)return;if(!/^https?:$/.test(location.protocol)){el.textContent='Estado ao vivo só no site publicado (não funciona a abrir o ficheiro no PC).';return}aoVivo(e.popup,el)});
// ---- histórico: última mudança em poucas palavras
function histR(r){const ev=hev(r).filter(e=>e[1]!=='saiu'),e=ev[ev.length-1];if(!e)return '';if(e[1]==='novo'||e[2]==null||e[3]==null)return 'desde '+dd(e[0]);
  const d=Math.round((e[3]-e[2])*100);return d?`${d<0?'↓ desceu':'↑ subiu'} ${Math.abs(d)} cênt.`:''}
// ---- bolhas: com o mapa afastado, os postos juntam-se por zonas; o anel mostra a proporção de cada cor
let bolL=null,bolOn=null,bolT=0,bolP=false;
const ZB=12;
function agrupa(on){const nova=!!on;if(on)bolOn=on;on=bolOn;if(!on||!marks.length)return;
  if(!bolP){bolP=true;bolL=L.layerGroup().addTo(map);
    marks.forEach(m=>{const o=m.openPopup;m.openPopup=function(...a){if(!map.hasLayer(this))this.addTo(map);return o.apply(this,a)}});
    const de=()=>{clearTimeout(bolT);bolT=setTimeout(()=>agrupa(),0)};map.on('zoomend',de);map.on('popupclose',de)}
  const z=map.getZoom(),junta=z<=ZB&&on.size>40&&!(RT.off&&RT.mos&&!RT.todos),so=new Set(),B=[];
  if(junta){const G=new Map(),T=72;on.forEach(i=>{const p=map.project(marks[i].getLatLng(),z),k=Math.floor(p.x/T)+','+Math.floor(p.y/T);let g=G.get(k);if(!g)G.set(k,g={x:0,y:0,m:[]});g.x+=p.x;g.y+=p.y;g.m.push(i)});
    [...G.values()].sort((a,b)=>b.m.length-a.m.length).forEach(g=>{const n=g.m.length,x=g.x/n,y=g.y/n;
      const v=B.find(b=>Math.hypot(b.x/b.m.length-x,b.y/b.m.length-y)<50);if(v){v.x+=g.x;v.y+=g.y;v.m.push(...g.m)}else B.push(g)});
    B.forEach(g=>{if(g.m.length>=5)g.b=true;else g.m.forEach(i=>so.add(i))})}
  bolL.clearLayers();
  B.filter(g=>g.b).forEach(g=>{const n=g.m.length,c={g:0,b:0,m:0,c:0,s:0};let mn=null;g.m.forEach(i=>{const r=P[i],e=ep(r);c[NIV(r)]++;if(e!=null&&(mn==null||e<mn))mn=e});
    let a=0;const an=Object.keys(c).filter(k=>c[k]).map(k=>{const s=`${COR[k]} ${a.toFixed(1)}% ${(a+=c[k]/n*100).toFixed(1)}%`;return s}).join(','),d=n<20?38:n<100?44:n<500?50:56,t=`${n.toLocaleString('pt-PT')} postos${mn==null?'':', a partir de '+eur(mn)+'/kWh'}`;
    L.marker(map.unproject([g.x/n,g.y/n],z),{icon:L.divIcon({className:'xbol',html:`<span style="background:conic-gradient(${an})"><b>${n.toLocaleString('pt-PT')}</b></span>`,iconSize:[d,d]}),title:t,alt:t}).on('click',()=>map.fitBounds(L.latLngBounds(g.m.map(i=>marks[i].getLatLng())).pad(.1),{maxZoom:Math.max(ZB+1,Math.ceil(z)+1)})).addTo(bolL)});
  ord.forEach(i=>{const mk=marks[i],v=on.has(i)&&(!junta||so.has(i)),h=map.hasLayer(mk);if(v&&!h)mk.addTo(map);else if(!v&&h&&!(mk.isPopupOpen()&&(on.has(i)||!nova)))mk.remove()})}
// ---- «Ruas»: no modo noturno usa um mapa escuro próprio em vez de inverter as cores
function ruas(at){const E='https://server.arcgisonline.com/ArcGIS/rest/services/',t=(s,o)=>L.tileLayer(E+s+'/MapServer/tile/{z}/{y}/{x}',{maxZoom:19,attribution:'&copy; Esri, HERE, Garmin, '+at,...o}),
  dia=[t('World_Street_Map')],noi=[t('Canvas/World_Dark_Gray_Base',{maxNativeZoom:16}),t('Canvas/World_Dark_Gray_Reference',{maxNativeZoom:16})],inv=[t('World_Street_Map',{className:'xinv'})],g=L.layerGroup();let ok=false,mau=false;
  // se o mapa escuro não responder, volta às ruas com as cores invertidas
  const po=()=>{const q=document.documentElement.dataset.theme!=='dark'?dia:mau?inv:noi;[dia,noi,inv].forEach(x=>{if(x!==q)x.forEach(l=>g.removeLayer(l))});q.forEach(l=>g.hasLayer(l)||g.addLayer(l))};
  noi[0].on('tileload',()=>ok=true);noi[0].on('tileerror',()=>{if(!ok&&!mau){mau=true;setTimeout(po,0)}});po();
  new MutationObserver(po).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});return g}
// ---- telemóvel: a lista e os filtros sobem num painel por cima do mapa (p espreita, h meio, f inteiro)
const TEL=matchMedia('(max-width:700px)');
function painel(e){const de=document.documentElement;de.dataset.painel=e;const b=$('xpn');if(b){b.setAttribute('aria-expanded',e!=='p');b.setAttribute('aria-label',e==='p'?'Mostrar a lista de postos':'Baixar a lista')}if(e==='p'){const s=document.querySelector('.side');if(s)s.scrollTop=0}}
function painelIni(){const sd=document.querySelector('.side'),cn=sd&&sd.querySelector('.cnt');if(!cn||$('xpn'))return;
  const b=document.createElement('button');b.type='button';b.id='xpn';b.className='xpn';b.innerHTML='<i></i>';cn.prepend(b);
  const xp=$('xpt'),xq=document.querySelector('.xq'),nt=document.querySelector('.xnote'),wr=document.querySelector('.wrap'),pF=$('xp-f');
  const arr=()=>{if(TEL.matches){if(xp)cn.after(xp);if(nt)sd.append(nt)}else{if(xp&&xq)xq.after(xp);if(nt)wr.after(nt)}};arr();TEL.addEventListener('change',arr);painel('p');
  if(pF){const f=document.createElement('p');f.className='xfv';f.innerHTML='<button type="button" id="xfvb"></button>';pF.append(f);f.firstChild.addEventListener('click',()=>{window.XMENU&&XMENU(null);painel('h')})}
  const alt=()=>document.documentElement.style.setProperty('--mh',$('map').clientHeight+'px');alt();
  const med=()=>document.documentElement.style.setProperty('--pk',cn.offsetHeight+'px');
  if(window.ResizeObserver){new ResizeObserver(med).observe(cn);let t;new ResizeObserver(()=>{clearTimeout(t);t=setTimeout(()=>{alt();map.invalidateSize({pan:false});fichaVe()},60)}).observe($('map'))}
  med();
  // arrastar pela pega ou tocar nela
  let y0=null,h0=0,mov=false;
  cn.addEventListener('pointerdown',e=>{if(!TEL.matches||e.target.closest('button:not(#xpn),a,select'))return;y0=e.clientY;h0=sd.offsetHeight;mov=false;try{cn.setPointerCapture(e.pointerId)}catch(_){}});
  cn.addEventListener('pointermove',e=>{if(y0==null)return;const d=y0-e.clientY;if(!mov&&Math.abs(d)<6)return;mov=true;sd.style.transition='none';sd.style.height=Math.max(cn.offsetHeight,h0+d)+'px'});
  const fim=e=>{if(y0==null)return;const d=y0-e.clientY,h=sd.offsetHeight;y0=null;sd.style.transition='';sd.style.height='';const E=document.documentElement.dataset.painel;
    if(!mov){if(e.type==='pointerup')painel(E==='p'?'h':'p');return}
    const v=innerHeight;painel(d>40&&E==='p'?(h>v*.68?'f':'h'):d<-40&&E==='h'?'p':h>v*.68?'f':h>v*.3?'h':'p')};
  cn.addEventListener('pointerup',fim);cn.addEventListener('pointercancel',fim);
  b.addEventListener('click',e=>{if(e.detail===0)painel(document.documentElement.dataset.painel==='p'?'h':'p')});
  map.on('popupopen',()=>{if(TEL.matches)painel('p')})}
// ---- Plano B: com a rota traçada e a página aberta, vigia as tomadas das paragens e propõe outra
let pbT=0,pbN=0,pbE=new Map(),pbI=new Set();
const pbEst=(i,c,mortos)=>{if(mortos&&mortos.includes(i)||morta(i,c))return 'O';const F=RT.fs.get(i)||[],m=F.filter(f=>c.ap?f.kw===c.kw:f.f===c.f&&(!f.kw||!c.kw||Math.abs(f.kw-c.kw)<1));return !m.length?null:m.some(f=>f.st==='AVAILABLE')?'A':m.some(f=>f.st==='CHARGING')?'C':null};
function pbPara(){clearTimeout(pbT);pbN++;pbE=new Map();pbI=new Set()}
function pbInicia(){pbPara();if((RT.par||[]).some(x=>x.tk))pbVe(true)}
async function pbVe(ja){const n=pbN;clearTimeout(pbT);const ps=(RT.par||[]).filter(x=>x.tk&&(!NAV.on||!NAV.rota||NAV.D.some(d=>d.i===x.i))).slice(0,12);if(!RT.off||!ps.length)return;
  if(document.visibilityState==='visible'){let mortos=[];if(!ja){mortos=await window.EVV(ps,1);if(n!==pbN)return}
    for(const x of ps){const e=pbEst(x.i,x.tk.c,mortos),a=pbE.get(x.i);if(!e||e===a)continue;pbE.set(x.i,e);
      if(e==='A'){if(a){pbTira(x);if(!pbI.has(x.i))toast(`✅ ${x.r[0]}: voltou a haver ${tomN(x.tk.c)} livre.`)}continue}
      if(pbI.has(x.i))continue;await pbAvisa(x,e,n);if(n!==pbN)return}}
  pbT=setTimeout(()=>pbVe(),90000)}
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'&&RT.off&&(RT.par||[]).length&&pbE.size)pbVe()});
const pbTira=x=>{const e=document.querySelector(`.xpb[data-i="${x.i}"]`);if(e)e.remove()};
async function pbAvisa(x,e,n){const k=RT.par.indexOf(x),A=(RT.alts[k]||[]).filter(y=>y.tk);let y=null;
  if(A.length){const m=await window.EVV(A,1);if(n!==pbN)return;y=A.find(q=>pbEst(q.i,q.tk.c,m)==='A')||null}
  pbTira(x);const q=e==='O'?'está fora de serviço':'está ocupado',d=document.createElement('div');d.className='xpb';d.dataset.i=x.i;d.setAttribute('role','alert');
  const df=y?y.tk.s.tot-x.tk.s.tot:0;
  d.innerHTML=`<p><b>${RT.par.length>1?`Paragem ${k+1}: `:''}${esc(x.r[0])} ${q} agora</b><small>${tomN(x.tk.c)}</small></p>`+(y?`<p>Em vez deste, tens livre <b>${esc(y.r[0])}</b><small>${esc(y.r[3])} · ${tomN(y.tk.c)} · a ${fk(y.off)} do caminho · ${fmin(y.tk.s.h)} · ≈ ${eur(y.tk.s.tot)} (${Math.abs(df)<.005?'o mesmo':(df>0?'mais ':'menos ')+eur(Math.abs(df))})</small></p>`:'<p>Não encontrei outra tomada livre confirmada perto do caminho. Continuo a ver.</p>')+
    `<div>${y?'<button type="button" class="xpbt">Trocar</button>':''}<button type="button" class="xpbm">${y?'Manter este':'Está bem'}</button></div>`;
  d.querySelector('.xpbm').addEventListener('click',()=>{pbI.add(x.i);d.remove()});
  if(y)d.querySelector('.xpbt').addEventListener('click',()=>trocar(k,y));
  if(NAV.on&&NAV.rota){$('xnva').append(d);fala(`Atenção: a paragem ${x.r[0]} ${q}.${y?' Há outra livre: '+y.r[0]+'.':''}`)}else $('rst').prepend(d);toast(`⚠️ ${x.r[0]} ${q}. ${y?'Há outro livre: vê na Rota.':''}`);bip();
  try{if(window.Notification&&Notification.permission==='granted'){const N=new Notification('Paragem '+(e==='O'?'fora de serviço':'ocupada'),{body:x.r[0]+(y?' · livre: '+y.r[0]:''),tag:'xpb'});N.onclick=()=>{focus();N.close()}}}catch(_){}}
async function trocar(k,y){const ps=RT.par.slice(),an=ps[k-1],kp=XV[$('rcar').value].kwh/num('rcs',17),velha=ps[k];
  if(an){const L=y.ch+(y.km-an.km+DVK*(y.off+an.off))/kp;if(L>an.L)ps[k-1]={...an,L}}
  ps[k]={r:y.r,i:y.i,km:y.km,off:y.off,ch:y.ch,L:y.L,sc:0};
  RT.fx={ps,al:RT.alts.map((g,q)=>q===k?[velha,...g.filter(z=>z.i!==y.i)]:g)};const nv=NAV.on&&NAV.rota;
  if(nv){const d=NAV.D.find(d=>d.i===velha.i);if(d)Object.assign(d,{lat:y.r[12],lon:y.r[13],n:y.r[0],i:y.i});$('xnva').innerHTML='';fala('Paragem trocada.');NAV.rec=0;navCalc()}
  await window.EVR();RT.fx=null}
// paragens escolhidas à mão («Trocar»): valem uma vez, no lugar da escolha automática
function fixa(){const f=RT.fx;RT.fx=null;RT.alts=f.al;return {stops:f.ps,gap:null}}
// ---- «Navegar aqui»: o mapa segue a posição, com a próxima viragem, o que falta e voz. Sem trânsito nem radares.
const NAV={on:false};
const M_DIR={'left':['vira à esquerda',-90],'slight left':['vira ligeiramente à esquerda',-45],'sharp left':['vira apertado à esquerda',-135],'right':['vira à direita',90],'slight right':['vira ligeiramente à direita',45],'sharp right':['vira apertado à direita',135],'straight':['segue em frente',0],'uturn':['faz inversão de marcha',180]};
const ORD_F=n=>['','primeira','segunda','terceira','quarta','quinta','sexta','sétima','oitava'][n]||n+'.ª';
// passo do OSRM -> {txt, a (ângulo da seta), k (tipo)} ou null se não houver nada a fazer
function passoTxt(s){const m=s.maneuver||{},t=m.type,d=M_DIR[m.modifier]||M_DIR.straight,L_=/left/.test(m.modifier||''),R_=/right/.test(m.modifier||''),lado=L_?'à esquerda':R_?'à direita':'em frente',nm=s.ref||s.name||'';
  const para=nm?' para '+nm:'';
  if(t==='arrive')return {txt:'chegada',a:0,k:'f'};
  if(t==='roundabout'||t==='rotary')return {txt:m.exit?`na rotunda, sai na ${ORD_F(m.exit)} saída`:'entra na rotunda',a:0,k:'o',n:m.exit,nm};
  if(t==='roundabout turn')return {txt:'na rotunda, '+d[0],a:d[1],k:'o',nm};
  if(t==='exit roundabout'||t==='exit rotary'||t==='depart'||t==='notification'||t==='new name')return null;
  if(t==='on ramp')return {txt:'entra na via de acesso '+lado+para,a:d[1],k:'s',nm};
  if(t==='off ramp')return {txt:'sai '+(L_||R_?lado:'na saída')+para,a:d[1]||45,k:'s',nm};
  if(t==='fork')return {txt:'mantém-te '+(L_||R_?lado:'em frente')+para,a:L_?-30:R_?30:0,k:'s',nm};
  if(t==='merge')return L_||R_?{txt:'entra na via '+lado,a:L_?-30:30,k:'s',nm}:null;
  if(!L_&&!R_&&m.modifier!=='uturn')return null;
  return {txt:d[0]+para,a:d[1],k:'s',nm}}
// Valhalla (evitar portagens) já dá as frases em português
const V_ANG={9:45,10:90,11:135,12:180,13:180,14:-135,15:-90,16:-45,18:45,19:-45,20:45,21:-45,23:30,24:-30,37:30,38:-30};
async function navRota(pts,sp){
  const linha=(co)=>{let c=0;const C=[0];for(let i=1;i<co.length;i++){c+=hav(co[i-1][1],co[i-1][0],co[i][1],co[i][0])*1000;C.push(c)}return C};
  if(sp){const r=await fetch('https://valhalla1.openstreetmap.de/route',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({locations:pts.map(p=>({lon:+p.lon,lat:+p.lat})),costing:'auto',costing_options:{auto:{use_tolls:0}},directions_options:{units:'km',language:'pt-PT'}})});if(!r.ok)throw new Error('HTTP '+r.status);
    const j=await r.json(),co=[],S_=[],fim=[];let ac=0;j.trip.legs.forEach((g,q)=>{const pl=window.EVP(g.shape),b=co.length?co.length-1:0;co.push(...(co.length?pl.slice(1):pl));
      g.maneuvers.forEach(m=>{const ch=m.type>=4&&m.type<=6;S_.push({i:b+m.begin_shape_index,t:m.time,p:ch?{txt:'chegada',a:0,k:'f'}:[1,2,3,7,8,27].includes(m.type)?null:{txt:m.instruction.replace(/\.$/,'').replace(/^./,x=>x.toLowerCase()),a:V_ANG[m.type]||0,k:m.type===26?'o':'s',n:m.roundabout_exit_count,nm:(m.street_names||[])[0]||''},leg:q})});fim.push(b+pl.length-1)});
    const C=linha(co);S_.forEach(s=>s.at=C[Math.min(s.i,C.length-1)]);return {co,C,S:S_,fim:fim.map(i=>C[i])}}
  const q=pts.map(p=>(+p.lon).toFixed(6)+','+(+p.lat).toFixed(6)).join(';')+'?overview=full&geometries=geojson&steps=true';let ult;
  for(const u of ['https://router.project-osrm.org/route/v1/driving/','https://routing.openstreetmap.de/routed-car/route/v1/driving/']){const ac=new AbortController(),tm=setTimeout(()=>ac.abort(),15000);
    try{const r=await fetch(u+q,{signal:ac.signal});if(!r.ok)throw new Error('HTTP '+r.status);const j=await r.json();if(j.code!=='Ok')throw new Error(j.code);
      const R=j.routes[0],co=R.geometry.coordinates,C=linha(co),tot=C[C.length-1]||1,S_=[],fim=[];let d=0;const k=tot/(R.legs.reduce((a,g)=>a+g.steps.reduce((x,s)=>x+s.distance,0),0)||1);
      R.legs.forEach((g,n)=>{g.steps.forEach(s=>{S_.push({at:d*k,t:s.duration,p:passoTxt(s),leg:n});d+=s.distance});fim.push(d*k)});return {co,C,S:S_,fim}}
    catch(e){ult=e}finally{clearTimeout(tm)}}
  throw ult}
function fala(t){if(NAV.mudo||!window.speechSynthesis)return;try{const u=new SpeechSynthesisUtterance(t);u.lang='pt-PT';const v=speechSynthesis.getVoices();u.voice=v.find(x=>/pt[-_]PT/i.test(x.lang))||v.find(x=>/^pt/i.test(x.lang))||null;u.rate=1.02;speechSynthesis.speak(u)}catch(e){}}
const distN=m=>m<30?'agora':m<1000?Math.max(50,Math.round(m/50)*50)+' m':m<10000?(m/1000).toFixed(1).replace('.',',')+' km':Math.round(m/1000)+' km';
const distF=m=>m<950?Math.max(50,Math.round(m/50)*50)+' metros':m<1500?'um quilómetro':Math.round(m/1000)+' quilómetros';
const seta=p=>p.k==='f'?'<svg viewBox="0 0 48 48"><path d="M14 42V8h22l-5 8 5 8H14"/></svg>':p.k==='o'?`<svg viewBox="0 0 48 48"><circle cx="24" cy="25" r="10"/><path d="M24 46V35M31 18l8-8M39 19v-9h-9"/></svg>`:`<svg viewBox="0 0 48 48">${Math.abs(p.a)>150?'<path d="M32 44V18a9 9 0 0 0-18 0v14M6 25l8 8 8-8"/>':p.a?`<path d="M24 44V30"/><g transform="rotate(${p.a} 24 28)"><path d="M24 30V8M15 17l9-9 9 9"/></g>`:'<path d="M24 44V8M13 19 24 8l11 11"/>'}</svg>`;
function navUi(){let t=$('xnvt');if(t)return;const w=$('map').parentNode;
  w.insertAdjacentHTML('beforeend',`<div id="xnvt" role="status"><span id="xnvs"></span><div><b id="xnvd"></b><span id="xnvx"></span></div></div><div id="xnva"></div><button type="button" id="xnvc" hidden>Centrar</button>
<div id="xnvb"><div><b id="xnvk"></b><span id="xnvh"></span></div><button type="button" id="xnvm" aria-pressed="false"></button><button type="button" id="xnvq">Terminar</button></div>`);
  $('xnvq').addEventListener('click',navFim);$('xnvc').addEventListener('click',()=>{NAV.seg=true;$('xnvc').hidden=true;navSegue(true)});
  $('xnvm').addEventListener('click',()=>{NAV.mudo=!NAV.mudo;try{localStorage.setItem('ev-voz',NAV.mudo?'0':'1')}catch(e){}if(NAV.mudo&&window.speechSynthesis)speechSynthesis.cancel();navVoz();if(!NAV.mudo)fala('Voz ligada.')});
  map.on('dragstart',()=>{if(NAV.on){NAV.seg=false;$('xnvc').hidden=false}})}
const navVoz=()=>{const b=$('xnvm');b.textContent=NAV.mudo?'Voz desligada':'Voz ligada';b.setAttribute('aria-pressed',!NAV.mudo)};
// D = destinos por ordem: {lat, lon, n (nome), i (posto, se for paragem para carregar)}
function navIni(D,op){if(!navigator.geolocation){toast('Este browser não dá a localização.');return}if(!D.length)return;navUi();if(NAV.on)navFim(true);
  Object.assign(NAV,{on:true,D:D.slice(),rota:!!(op&&op.rota),sp:!!(op&&op.sp),R:null,pos:null,seg:true,av:{},fora:0,rec:0,cal:false,ch:false,at:0,seq:(NAV.seq||0)+1});try{NAV.mudo=localStorage.getItem('ev-voz')==='0'}catch(e){}
  document.documentElement.dataset.nav='1';map.closePopup();navVoz();$('xnvs').innerHTML='';$('xnvd').textContent='A obter a tua localização…';$('xnvx').textContent=D[0].n?'Destino: '+D[0].n:'';$('xnvk').textContent='';$('xnvh').textContent='';$('xnvc').hidden=true;$('xnva').innerHTML='';
  if(!NAV.lay)NAV.lay=L.layerGroup();NAV.lay.clearLayers().addTo(map);if(map.hasLayer(RT.lay)){map.removeLayer(RT.lay);NAV.tir=true}setTimeout(()=>map.invalidateSize({pan:false}),50);
  fala('A iniciar a navegação.');const lk=()=>{try{navigator.wakeLock&&navigator.wakeLock.request('screen').then(l=>{if(NAV.on)NAV.lk=l;else l.release()}).catch(()=>{})}catch(e){}};lk();NAV.lkf=lk;
  NAV.w=navigator.geolocation.watchPosition(p=>navPos(p.coords),e=>{if(!NAV.pos){$('xnvd').textContent=e.code===1?'Sem acesso à localização':'Sem sinal de GPS';$('xnvx').textContent=e.code===1?'Autoriza a localização para este site e tenta outra vez.':'A tentar outra vez…'}},{enableHighAccuracy:true,maximumAge:1000,timeout:20000})}
function navFim(){if(!NAV.on)return;NAV.on=false;NAV.seq++;if(NAV.w!=null)navigator.geolocation.clearWatch(NAV.w);NAV.w=null;if(NAV.lk){NAV.lk.release().catch(()=>{});NAV.lk=null}if(window.speechSynthesis)speechSynthesis.cancel();
  NAV.lay.remove();NAV.mk=null;if(NAV.tir){NAV.tir=false;RT.lay.addTo(map)}delete document.documentElement.dataset.nav;setTimeout(()=>map.invalidateSize({pan:false}),50)}
document.addEventListener('visibilitychange',()=>{if(NAV.on&&document.visibilityState==='visible'&&NAV.lkf)NAV.lkf()});
async function navCalc(){if(NAV.cal||!NAV.pos)return;NAV.cal=true;NAV.rec=Date.now();const sq=NAV.seq;let R=null;
  try{R=await navRota([NAV.pos,...NAV.D],NAV.sp)}catch(e){if(NAV.sp)try{R=await navRota([NAV.pos,...NAV.D],false)}catch(_){}}
  NAV.cal=false;if(!NAV.on||sq!==NAV.seq)return;
  if(!R){if(!NAV.R){$('xnvd').textContent='Sem resposta do serviço de rotas';$('xnvx').textContent='Volto a tentar daqui a pouco.'}return}
  NAV.R=R;NAV.at=0;NAV.leg=0;NAV.av={};NAV.fora=0;NAV.lay.clearLayers();NAV.mk=null;const ll=R.co.map(p=>[p[1],p[0]]);
  L.polyline(ll,{renderer:RT.rr,color:'#fff',weight:12,opacity:.9,interactive:false}).addTo(NAV.lay);L.polyline(ll,{renderer:RT.rr,color:'#1d6ff2',weight:8,opacity:1,interactive:false}).addTo(NAV.lay);
  NAV.D.forEach((d,k)=>L.marker([d.lat,d.lon],{icon:L.divIcon({className:'',html:`<b class="sn ${k===NAV.D.length-1&&d.i==null?'od':''}">${d.i!=null?'⚡':k===NAV.D.length-1?'B':k+1}</b>`,iconSize:[28,28],iconAnchor:[14,14]}),interactive:false}).addTo(NAV.lay));navDes()}
// ponto da rota mais perto da posição, à frente do que já foi feito
function navLiga(p){const R=NAV.R,kx=111320*Math.cos(p.lat*Math.PI/180),ky=110574,px=p.lon*kx,py=p.lat*ky;const bus=(de,ate)=>{let b=null;for(let i=1;i<R.co.length;i++){if(R.C[i]<de||R.C[i-1]>ate)continue;const ax=R.co[i-1][0]*kx,ay=R.co[i-1][1]*ky,dx=R.co[i][0]*kx-ax,dy=R.co[i][1]*ky-ay,l2=dx*dx+dy*dy;let t=l2?((px-ax)*dx+(py-ay)*dy)/l2:0;t=t<0?0:t>1?1:t;const d=Math.hypot(px-ax-t*dx,py-ay-t*dy);if(!b||d<b.d)b={d,at:R.C[i-1]+t*Math.sqrt(l2),a:Math.atan2(dx,dy)*180/Math.PI,lat:(ay+t*dy)/ky,lon:(ax+t*dx)/kx}}return b};
  const f=bus(NAV.at-60,NAV.at+1500);return f&&f.d<70?f:bus(NAV.at-60,Infinity)||f}
function navPos(c){if(!NAV.on)return;const a=NAV.pos,p={lat:c.latitude,lon:c.longitude,ac:c.accuracy||20,v:c.speed!=null&&isFinite(c.speed)?c.speed*3.6:null,h:c.heading!=null&&isFinite(c.heading)?c.heading:null};
  if(a){const d=hav(a.lat,a.lon,p.lat,p.lon)*1000;if(p.h==null)p.h=d>8?Math.atan2((p.lon-a.lon)*Math.cos(p.lat*Math.PI/180),p.lat-a.lat)*180/Math.PI:a.h}
  NAV.pos=p;ME={lat:p.lat,lon:p.lon,acc:p.ac};
  if(!NAV.R){if(Date.now()-NAV.rec>8000||!NAV.rec)navCalc();navSegue();return}
  const l=navLiga(p);NAV.l=l;if(!l)return;
  if(l.d>Math.max(60,p.ac*1.5)){NAV.fora++;if(NAV.fora>=3&&Date.now()-NAV.rec>12000&&!NAV.ch){fala('A recalcular.');navCalc()}}else{NAV.fora=0;NAV.at=Math.max(NAV.at-30,l.at)}
  navDes();navSegue()}
function navDes(){const R=NAV.R;if(!R)return;const at=NAV.at,tot=R.C[R.C.length-1];
  // paragens já alcançadas
  while(NAV.D.length&&R.fim.length&&at>=R.fim[0]-45){const d=NAV.D.shift();R.fim.shift();NAV.leg++;const n=NAV.D.length;fala(n?`Chegaste a ${d.n||'uma paragem'}.`:`Chegaste ao destino${d.n?', '+d.n:''}.`);if(!n)NAV.ch=true}
  if(NAV.ch){$('xnvs').innerHTML=seta({k:'f'});$('xnvd').textContent='Chegaste';$('xnvx').textContent='';$('xnvk').textContent='';$('xnvh').textContent='';return}
  const k=R.S.findIndex(s=>s.p&&s.at>at+8),s=k<0?null:R.S[k];
  if(s){const d=s.at-at,pa=s.p.k==='f'&&NAV.D[s.leg-NAV.leg],nm=pa&&pa.n;$('xnvs').innerHTML=seta(s.p)+(s.p.k==='o'&&s.p.n?`<i>${s.p.n}</i>`:'');$('xnvd').textContent=distN(d);
    const t=s.p.k==='f'?(pa&&pa.i!=null?'chegas ao posto '+nm:'chegas ao destino'+(nm?', '+nm:'')):s.p.txt;$('xnvx').textContent=t.replace(/^./,c=>c.toUpperCase());
    const A=NAV.av[k]=NAV.av[k]||{},v=NAV.pos&&NAV.pos.v||40,lim=v>80?[2000,600,150]:v>50?[1000,300,80]:[400,120,40];
    if(s.p.k!=='f'||d<lim[1]){for(let q=2;q>=0;q--)if(d<=lim[q]){if(!A[q]){for(let z=0;z<=q;z++)A[z]=1;fala(q===2?t:`Daqui a ${distF(d)}, ${t}.`)}break}}}
  let seg=0;R.S.forEach((x,i)=>{const f=i+1<R.S.length?R.S[i+1].at:tot;if(f<=at)return;const l=f-x.at;seg+=x.t*(l>0?Math.min(1,(f-Math.max(at,x.at))/l):0)});
  const h=new Date(Date.now()+seg*1000),pr=NAV.D[0],mais=NAV.D.length>1;$('xnvk').textContent=fk((tot-at)/1000)+' · '+fmin(seg/3600);
  $('xnvh').textContent=`Chegas às ${h.toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'})}${mais?`, sem contar as paragens. Próxima: ${pr.n||'paragem'}, a ${fk((R.fim[0]-at)/1000)}`:''}`}
function navSegue(ja){const p=NAV.pos;if(!p)return;const l=NAV.l,na=l&&l.d<30,q=na?[l.lat,l.lon]:[p.lat,p.lon],an=na?l.a:p.h||0;
  if(!NAV.mk)NAV.mk=L.marker(q,{icon:L.divIcon({className:'xnvp',html:'<svg viewBox="0 0 48 48"><circle cx="24" cy="24" r="21"/><path d="M24 9 36 36 24 29 12 36z"/></svg>',iconSize:[48,48],iconAnchor:[24,24]}),zIndexOffset:2000,interactive:false}).addTo(NAV.lay);
  NAV.mk.setLatLng(q);const e=NAV.mk.getElement();if(e)e.firstChild.style.transform=`rotate(${an}deg)`;
  if(!NAV.seg)return;const v=p.v||0,z=v>85?15:v>45?16:17,zz=NAV.z&&Math.abs(NAV.z-z)<1?NAV.z:z;NAV.z=zz;const pt=map.project(q,zz),al=map.getSize().y*.18;pt.y-=al;map.setView(map.unproject(pt,zz),zz,{animate:!ja,duration:.6,easeLinearity:1})}
// destinos da rota traçada: intermédias e paragens por ordem, e o destino
function navRotaIni(){const o=RT.nv;if(!o)return;const D=o.todas.map(x=>{const s=(RT.par||[]).find(y=>y.r[12]===x.lat&&y.r[13]===x.lon);return {lat:x.lat,lon:x.lon,n:s?s.r[0]:'',i:s?s.i:null}});navIni([...D,{lat:o.d.lat,lon:o.d.lon,n:''}],{rota:true,sp:!!($('rtol')&&$('rtol').checked)})}
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('[data-nav-i],[data-nav-r]');if(!b)return;if(b.dataset.navR){navRotaIni();return}const r=P[+b.dataset.navI];if(r)navIni([{lat:r[12],lon:r[13],n:r[0],i:+b.dataset.navI}])});
return {mb,cart,semAt,cab,obd:{S,sv,XV,curva},evL,agrupa,ruas,op:opP,fixa,pbInicia,pbPara,opOk,kwOk,favOk,cmp,li,star,pop,pf:popF,apos:aposRender,init,pick,rsum,rotaF,rotaFim,rotaLs,rotaCard,filtrada:()=>!!S.rf,tomar,tomadas,morta,tomN,parTxt,vivo,fit:()=>{const f=fitNx;fitNx=false;return f}};
})();
window.EVX=X;
/*/xt*/
"""
X_COR = "const COR={g:'#22a06b',b:'#1d5fd1',m:'#eda320',c:'#c2372b',s:'#a9b2ba'},nivE=(e,z)=>e==null?'s':(z&&e<0.20)||e===0?'g':e<0.20?'b':e<0.45?'m':'c',NIV=r=>{const b=X.mb(r);return b?nivE(b.pe,b.zero):nivE(epE(r))},colorOf=r=>COR[NIV(r)];"
# epE = Electroverse; ep = o mais barato de todos os cartoes, com tudo incluido (X.mb)
X_EP = "const epE=r=>r[7]==null?null:r[7]*(1-disc(r)),ep=r=>{const b=X.mb(r);return b?b.pe:epE(r)};"
X_CAT = "const catOf=r=>{const b=X.mb(r);return b?(b.zero&&b.pe<0.20?(b.c.fee||b.c.mn?'a':'g'):b.pe<0.20?'p':'c'):(r[7]==null||r[7]===0)?r[11]:(epE(r)<0.20?'p':'c')};"
X_HOOKS = [
    (".bindPopup(()=>pop(r),", ".bindPopup(()=>X.pf(pop(r)),"),
    (".bindPopup(()=>pop(x.r),", ".bindPopup(()=>X.pf(pop(x.r)),"),
    ("&&(!st.op||r[4]===st.op)", "&&X.opOk(r)"),
    ("&&(st.kw<0?((+r[5]||0)>0&&(+r[5]||0)<=-st.kw):(+r[5]||0)>=st.kw)", "&&X.kwOk(r)&&X.favOk(r)"),
    (".sort((x,y)=>RT.off?RT.at[x[1]]-RT.at[y[1]]:(ep(x[0])??9)", ".sort((x,y)=>RT.off?RT.at[x[1]]-RT.at[y[1]]:X.cmp(x,y)||(ep(x[0])??9)"),
    ('<span class="nm">${esc(r[0])}', '<span class="nm">${X.star(r)}${esc(r[0])}'),
    ("<span class=\"pr\">${ep(r)==null?'—':eur(ep(r))}</span>", "<span class=\"pr\">${ep(r)==null?'—':eur(ep(r))}${X.li(r,i)}</span>"),
    ('<div class="lv" data-p=', '${X.pop(r)}<div class="lv" data-p='),
    ("(st.loc||st.op)", "(st.loc||st.op||X.fit())"),
    ("  list();\n  if(fit&&cur.length", "  list();X.apos();\n  if(fit&&cur.length"),
    ("<tr><td>Preço mais baixo</td><td>${k(ep(r))}", "<tr><td>Preço mais baixo na Electroverse</td><td>${k(epE(r))}"),
    ("&&(!st.na||!r[9])", "&&(!st.na||X.semAt(r))"),
    ("<span>${r[9]?'+ '+eur(r[9])+' ativ.':'sem ativação'}</span>", "<span>${X.cart(r)}</span>"),
    ("marks[i].setStyle({fillColor:colorOf(r)})", "marks[i].setStyle({fillColor:colorOf(r),radius:ep(r)!=null&&ep(r)<.2?7:4.5})"),
    ("  sync();render();\n  const dk=", "  X.init();/*xh*/sync();render();\n  const dk="),
    ("function pickStops(total,first,au){", "function pickStops(total,first,au){const xp=X.pick(total,first,au);if(xp)return xp;"),
    ("    if(fail)h+='<div class=\"err\">", "    h+=X.rsum(stops);\n    if(fail)h+='<div class=\"err\">"),
    (":'Estado ao vivo indisponível agora.'}", ":'Estado ao vivo indisponível agora.';X.vivo(el,j)}"),
]


NOME_SITE = "Poupar como um Xixaro"


def versao_site():
    """Identifica a versao do codigo do site: muda quando este ficheiro muda, nao quando so mudam os dados."""
    import hashlib
    with open(os.path.abspath(__file__), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


def _nome_site(html):
    """Titulo da pagina e cabecalho com o nome do site (o endereco fica igual)."""
    import re
    html = re.sub(r"<title>[^<]*</title>", f"<title>{NOME_SITE}</title>", html, count=1)
    html = re.sub(r"(<h1[^>]*>)[^<]*(</h1>)", lambda m: m.group(1) + NOME_SITE + m.group(2), html, count=1)
    html = re.sub(r'<meta name="(?:application-name|apple-mobile-web-app-title)" content="[^"]*">', "", html)
    return html.replace("</title>", f'</title><meta name="application-name" content="{NOME_SITE}"><meta name="apple-mobile-web-app-title" content="{NOME_SITE}">', 1)


COMB_URL = "https://raw.githubusercontent.com/datasets/eu-fuel-prices/main/data/fuel-prices.csv"


def comb_ler(html):
    """Precos medios mensais do combustivel ja guardados na pagina: {"t": dia da leitura, "m": {"AAAA-MM": [gasolina, gasoleo]}}."""
    import json, re
    x = re.search(r"<!--xcb--><script>window\.COMB=(\{.*?\})</script><!--/xcb-->", html, flags=re.S)
    try:
        return json.loads(x.group(1)) if x else None
    except ValueError:
        return None


def aplicar_comb(html):
    """Media mensal dos precos semanais de Portugal com impostos (Comissao Europeia, Weekly Oil Bulletin, via DataHub).
    Le a fonte uma vez por dia; se falhar, ficam os precos que ja estavam na pagina."""
    import csv, io, json, re, time, urllib.request
    dados, hoje = comb_ler(html), time.strftime("%Y-%m-%d")
    if not dados or dados.get("t") != hoje:
        try:
            with urllib.request.urlopen(urllib.request.Request(COMB_URL, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as r:
                txt = r.read().decode("utf-8")
            M = {}
            for q in csv.DictReader(io.StringIO(txt)):
                if q["country_code"] == "PT" and q["date"] >= "2010" and q["petrol_with_tax"] and q["diesel_with_tax"]:
                    M.setdefault(q["date"][:7], []).append((float(q["petrol_with_tax"]), float(q["diesel_with_tax"])))
            m = {k: [round(sum(x[i] for x in v) / len(v), 3) for i in (0, 1)] for k, v in sorted(M.items())}
            if len(m) < 150 or not all(0.5 < p < 4 for v in m.values() for p in v):
                raise ValueError("dados inesperados")
            dados = {"t": hoje, "m": m}
        except Exception as ex:
            print("Precos do combustivel: nao foi possivel atualizar (%s); ficam os anteriores." % ex)
    if not dados:
        return html
    s = re.sub(r"<!--xcb-->.*?<!--/xcb-->", "", html, flags=re.S)
    return s.replace("</head>", "<!--xcb--><script>window.COMB=%s</script><!--/xcb--></head>" % json.dumps(dados, separators=(",", ":")), 1)


def preco_comb(fuel, m, site="cf/site/index.html"):
    """EUR/L no mes m: o preco fixo escrito no site ou, sem ele, a media desse mes."""
    if fuel.get("px"):
        return float(fuel["px"])
    try:
        with open(site, encoding="utf-8") as f:
            M = (comb_ler(f.read()) or {}).get("m")
    except OSError:
        M = None
    if not M:
        return float(fuel.get("p") or 1.7)
    return M[m if m in M else max(M) if m > max(M) else min(M)][1 if fuel.get("t") == "d" else 0]


def aplicar_extras_ui(html):
    """Filtros de potencia (AC/DC) e operadores, custo estimado por ficha com curva de carga, historico de preco,
    favoritos, rotas guardadas e localizacao. Blocos marcados: retira e volta a pôr. Se a pagina nao tiver
    os trechos esperados, deixa-a como esta (nao estraga a atualizacao)."""
    import re
    html = aplicar_comb(_nome_site(html))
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
                     ("// ---------- Rotas ----------", X_JS.replace("__VERSAO__", versao_site()) + "// ---------- Rotas ----------")):
            if s.count(a) != 1:
                raise ValueError(a)
            s = s.replace(a, b)
    except ValueError as e:
        print(f"  aviso: extras do site nao aplicados (falta o trecho {str(e)[:60]!r}); o resto foi atualizado.")
        return html
    # quatro cores por preco do kWh (e cinzento sem preco); o tamanho destaca os baratos
    s = re.sub(r"^const (?:colorOf|COR)=.*$", lambda _: X_COR, s, flags=re.M)
    s = re.sub(r"^const (?:ep|epE)=r=>.*$", lambda _: X_EP, s, flags=re.M)
    s = re.sub(r"^const catOf=.*$", lambda _: X_CAT, s, flags=re.M)
    s = s.replace("O preço mostrado é o mais baixo do posto; a taxa de ativação e o custo por minuto somam-se ao kWh.", "O preço mostrado é o mais baixo entre a Electroverse e os teus cartões (Mais › Preços), já com ativação e minutos, para uma carga com o teu carro à hora atual.")
    s = re.sub(r"radius:(?:r\[15\]|ep\(r\))!=null[^}]*?,fillColor:colorOf\(r\),fillOpacity:[^}]*?\}", "radius:ep(r)!=null&&ep(r)<.2?7:4.5,weight:1,color:'#fff',fillColor:colorOf(r),fillOpacity:.9}", s)
    s = s.replace("Cores: azul até 0,20 €/kWh, amarelo", "Cores: verde a 0 €/kWh (pode haver ativação), azul até 0,20 €/kWh, amarelo")
    s = re.sub(r"Azul, âmbar e magenta têm.*?abaixo de 0,36 €/kWh;", "Cores: verde a 0 €/kWh (pode haver ativação), azul até 0,20 €/kWh, amarelo de 0,20 a 0,45 €/kWh e vermelho a partir de 0,45 €/kWh; os pontos maiores são os baratos;", s, count=1, flags=re.S)
    if s.count("Os preços na Electroverse mudam:") == 1:
        s = s.replace("Os preços na Electroverse mudam:", X_NOTA + "Os preços na Electroverse mudam:")
    s = s.replace("radius:r[15]!=null?10:big(r[11])?7:5,weight:r[15]!=null?4:big(r[11])?2:1,color:r[15]!=null?'#111':'#fff'",
                  "radius:r[15]!=null?8:big(r[11])?7:5,weight:r[15]!=null?2.5:big(r[11])?1.5:1,color:r[15]!=null?'#063a52':'#fff'")
    return s


X_OBD = r"""<!--xobd--><style id="xobdcss">
.xob{min-height:44px;padding:0 14px;border:1.5px solid var(--bd);border-radius:22px;background:var(--bg);color:var(--ink);font:inherit;font-size:14px;cursor:pointer}
.xobd{width:min(460px,94vw);max-height:88vh;overflow-y:auto;box-sizing:border-box;padding:16px;border:1.5px solid var(--bd);border-radius:14px;background:var(--bg);color:var(--ink);font-size:15px}
.xobd::backdrop{background:#0008}.xobd h3{margin:0 0 8px;font-size:18px}.xobd p{margin:8px 0}.xobd small{color:var(--mute)}
.xobd button{min-height:44px;padding:0 14px;margin:4px 4px 4px 0;border:1.5px solid var(--bd);border-radius:10px;background:var(--card);color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
.xobd button.go{background:var(--p);color:#fff;border-color:var(--p)}.xobd button:disabled{opacity:.5}.xobd [hidden]{display:none!important}
.xobv{display:grid;grid-template-columns:1fr auto;gap:4px 12px;margin:10px 0}.xobv b{text-align:right}.xobv .g{font-size:26px}
#xobm{padding:8px 10px;border-radius:8px;background:var(--card);white-space:pre-line}#xoba{padding:12px;border-radius:10px;background:#fff4d6;color:#5c3d00;font-weight:600}.xobd input[type=number]{width:4.5em;min-height:40px;font:inherit}.xobd select{min-height:44px;font:inherit}.xobd details{margin:10px 0}.xobd summary{min-height:36px;cursor:pointer;font-weight:600}.xobg{width:100%;display:block}.xobg text{font-size:11px;fill:var(--mute)}.xobg line{stroke:var(--line)}.xobg path{fill:none;stroke:var(--p);stroke-width:2}.xobg circle{fill:var(--p);stroke:var(--bg);stroke-width:2}.xoia{border-left:4px solid #c62828;padding:6px 10px}.xott{grid-column:1/-1}.xott:empty{display:none}.xott svg{width:100%;display:block}.xott text{font-size:12px;fill:var(--ink)}.xott text.xotk{fill:#fff;font-weight:600}.xotv{fill:var(--line)}.xott p{display:flex;gap:8px;align-items:center;margin:4px 0;font-size:14px}.xott p i{flex:none;width:12px;height:12px;border-radius:50%}.xott em{font-style:normal;font-size:12px;padding:1px 7px;border-radius:9px;border:1px solid var(--line);white-space:nowrap}.xott em.r{border-color:#1a7f37}.xosl{display:inline-block;padding:1px 8px;border-radius:10px;color:#fff;font-weight:600;white-space:nowrap}.xosb{background:#1a7f37}.xosa{background:#a85400}.xosm{background:#c62828}.xobg circle.xocb{fill:#1a9a45}.xobg circle.xoca{fill:#e07b00}.xobg circle.xocm{fill:#d32f2f}.xobg line.xola{stroke:#e07b00;stroke-dasharray:4 3}.xobg line.xolm{stroke:#d32f2f;stroke-dasharray:4 3}.xobd table{width:100%;border-collapse:collapse}.xobd td,.xobd th{text-align:left;padding:4px;border-bottom:1px solid var(--line);font-size:13px}
#xobl{width:100%;box-sizing:border-box;font:12px monospace}
</style>
<dialog class="xobd" id="xobd" aria-labelledby="xobt"><h3 id="xobt">🔋 Ler do carro</h3>
<p><label>Carro <select id="xobk"><option value="kia">Kia e-Niro</option><option value="ford">Ford Explorer (experimental)</option></select></label></p><p id="xoba" role="alert" hidden></p>
<p id="xobm" role="status"></p>
<div id="xobc"><p><b>1.</b> Liga o dongle à ficha OBD e liga o carro (ou põe-no a carregar). Fecha o Car Scanner ou outra app que use o dongle.</p>
<p><b>2.</b> Nas definições de Bluetooth do telemóvel, emparelha o dongle (costuma chamar-se OBDII; o PIN costuma ser 1234 ou 0000).</p>
<p><b>3.</b> Tenta primeiro este:<br><button type="button" class="go" id="xobs">Ligar ao dongle</button></p>
<p>O dongle não aparece na lista ou dá erro? Pode ser do outro tipo de Bluetooth:<br><button type="button" id="xobb">Tentar Bluetooth LE</button></p></div>
<div id="xobr" hidden><div class="xobv"><span>Bateria</span><b class="g" id="xo-soc"></b><span>Energia na bateria (estimativa)</span><b id="xo-kr"></b><span id="xo-kl">Potência</span><b class="g" id="xo-kw"></b><span>Temperatura dos módulos</span><b id="xo-t"></b><div class="xott" id="xo-tt"></div><span id="xo-sl">Saúde da bateria</span><b id="xo-soh"></b><span id="xo-cpl">Capacidade medida</span><b id="xo-cp"></b><span>Conta-quilómetros</span><b id="xo-km"></b></div>
<details id="xobdd"><summary>🔎 Mais dados da bateria</summary><div class="xobv"><span>Carga real</span><b id="xo-sr"></b><span>Tensão</span><b id="xo-v"></b><span>Corrente</span><b id="xo-a"></b><span>Diferença entre células</span><b id="xo-cd"></b><span id="xo-ml">Média nesta ligação</span><b id="xo-cm"></b><span>Célula mais baixa</span><b id="xo-cl"></b><span>Célula mais alta</span><b id="xo-ch"></b><span id="xo-dl">Célula com mais desgaste</span><b id="xo-dt"></b><span>Energia total carregada</span><b id="xo-ec"></b><span>Energia total descarregada</span><b id="xo-ed"></b><span>Bateria de 12 V</span><b id="xo-12"></b><span id="xo-hl">Aquecimento da bateria</span><b id="xo-ht"></b><span id="xo-il">Resistência de isolamento</span><b id="xo-is"></b></div><div id="xo-ia"></div><small id="xo-hn"></small><small>O Kia mede as células em passos de 20 mV: ver 0 ou 20 de uma leitura para a outra é normal. A média é mais fina e aparece quando a tensão variou o suficiente, por exemplo ao fim de cerca de meia hora a carregar com o dongle ligado. As cores do termómetro mostram os kW que o Kia aceita num posto rápido, pelo módulo mais frio, segundo medições de donos; em casa a velocidade não muda. A célula com mais desgaste é a que o próprio Kia indica, e a saúde da bateria é a dela; com 100 % ainda não há desgaste que ele consiga medir. A resistência de isolamento mostra se a alta tensão está bem isolada da carroçaria: quanto mais alta, melhor. Bom: acima de 900 kΩ. Atenção: de 206 a 900. Mau: abaixo de 206. O e-Niro de 2019 só mede até 1000. A energia na bateria é calculada: capacidade útil × saúde × percentagem do painel. O e-Niro de 2019 não dá esse valor diretamente. A carga real inclui a reserva que o painel não mostra. A energia total é desde novo e conta também a recuperada a travar.</small></details>
<p id="xobn"></p><p><label>Avisar aos <input type="number" id="xobz" min="20" max="100" step="5" inputmode="numeric"> %</label> <label><input type="checkbox" id="xobw"> e quando deixar de compensar</label></p><small>O aviso toca com esta página aberta e o ecrã ligado. O ecrã fica ligado enquanto carrega.</small><br>
<button type="button" class="go" id="xobu">Usar na rota</button><button type="button" id="xobi">⚡ Começar carregamento</button><button type="button" id="xobf" hidden>🏁 Terminar carregamento</button></div>
<div id="xobe" hidden><p id="xobet"></p><button type="button" class="go" id="xobh">🏠 Foi em casa</button><button type="button" id="xobp">🔌 Foi num posto</button><button type="button" id="xobx">Descartar</button></div>
<p><button type="button" id="xobq">Fechar</button></p>
<details id="xobcd" hidden><summary>⚡ Rápidos e lentos <small id="xobcs"></small></summary><div id="xobct"></div></details>
<details id="xobgd"><summary>📈 Saúde da bateria do Kia</summary><div id="xobg"></div></details>
<details id="xobed"><summary>📊 Diferença entre células</summary><div id="xobce"></div></details>
<details><summary>Detalhes técnicos (se algo falhar)</summary><textarea id="xobl" rows="8" readonly aria-label="Registo técnico"></textarea><button type="button" id="xoby">Copiar</button></details></dialog>
<script>/*xobd*/
window.addEventListener('load',()=>{
const $=i=>document.getElementById(i),K='ev-obd',pt=(v,d)=>v.toLocaleString('pt-PT',{minimumFractionDigits:d,maximumFractionDigits:d});
if(!$('xobd')||!$('xobd').showModal)return;
let D={};try{D=JSON.parse(localStorage.getItem(K)||'{}')||{}}catch(e){}
const save=()=>{try{localStorage.setItem(K,JSON.stringify(D))}catch(e){}};
const Q=window.EVX&&window.EVX.obd||null,CK=()=>D.car==='ford'?'ford':'kia',CN={kia:'Kia',ford:'Ford'};
if(D.alvo==null)D.alvo=80;if(D.comp==null)D.comp=true;
let cap=null,mxp=0,mal=0,avisado={},som=null,lock=null,link=null,rx='',wake=null,last=null,tm=null,LG=[],busy=false,gen=0;
const say=t=>{$('xobm').textContent=t;$('xobm').hidden=!t};
const log=t=>{LG.push(t);LG=LG.slice(-120);$('xobl').value=LG.join('\n')};
const feed=t=>{rx+=t;if(rx.includes('>')&&wake)wake()};
class Erro extends Error{}
// ---- ligação: Bluetooth clássico (porta série) ou Bluetooth LE
async function abrirSerie(port){
  await port.open({baudRate:38400});
  const w=port.writable.getWriter(),r=port.readable.getReader(),td=new TextDecoder(),L={tipo:'clássico',ok:true};
  (async()=>{try{for(;;){const {value,done}=await r.read();if(done)break;feed(td.decode(value,{stream:true}))}}catch(e){log('! '+e.message)}caiu(L)})();
  L.send=s=>w.write(new TextEncoder().encode(s));
  L.close=async()=>{L.ok=false;try{await r.cancel()}catch(e){}try{r.releaseLock();w.releaseLock()}catch(e){}try{await port.close()}catch(e){}};
  return L}
const u=x=>'0000'+x+'-0000-1000-8000-00805f9b34fb';
const SV=[u('fff0'),u('ffe0'),u('18f0'),u('ffb0'),'e7810a71-73ae-499d-8c15-faa9aef0c3f2','6e400001-b5a3-f393-e0a9-e50e24dcca9e','49535343-fe7d-4ae5-8fa9-9fafd205e455'];
async function abrirBLE(dev){
  const g=await dev.gatt.connect(),L={tipo:'LE',ok:true},td=new TextDecoder();
  try{
    let svs=[];try{svs=await g.getPrimaryServices()}catch(e){}
    for(const s of svs){const cs=await s.getCharacteristics();log('serviço '+s.uuid+': '+cs.map(c=>c.uuid.slice(4,8)).join(','));
      const n=cs.find(c=>c.properties.notify||c.properties.indicate),w=cs.find(c=>c!==n&&(c.properties.write||c.properties.writeWithoutResponse))||cs.find(c=>c.properties.write||c.properties.writeWithoutResponse);
      if(!n||!w)continue;
      const ou=e=>feed(td.decode(e.target.value));await n.startNotifications();n.addEventListener('characteristicvaluechanged',ou);L.off=()=>n.removeEventListener('characteristicvaluechanged',ou);
      L.send=async t=>{const b=new TextEncoder().encode(t);for(let i=0;i<b.length;i+=20){const p=b.slice(i,i+20);if(w.properties.write)await w.writeValueWithResponse(p);else await w.writeValueWithoutResponse(p)}};
      break}
    if(!L.send)throw new Erro('Este aparelho não parece ser um dongle OBD que o site conheça. Copia os detalhes técnicos e envia-mos.');
  }catch(e){try{g.disconnect()}catch(_){}throw e}
  dev.addEventListener('gattserverdisconnected',()=>caiu(L),{once:true});
  L.close=async()=>{L.ok=false;L.off();try{g.disconnect()}catch(e){}};
  return L}
function caiu(L){if(!L.ok)return;L.ok=false;if(L.off)L.off();if(link===L){link=null;gen++;clearTimeout(tm);if(wake)wake();vista();say('A ligação ao dongle caiu. Aproxima o telemóvel e liga outra vez.')}}
// ---- comandos ELM327 (só leitura)
async function cmd(c,ms=5000){
  if(!link)throw new Erro('A ligação ao dongle caiu.');
  rx='';let t;const p=new Promise(ok=>{wake=ok;t=setTimeout(ok,ms)});
  try{await link.send(c+'\r');if(!rx.includes('>'))await p}finally{clearTimeout(t);wake=null}
  const r=rx;log('> '+c+'\n'+r.replace(/[\r\n]+/g,' | ').trim());
  if(!r.includes('>'))throw new Erro('O dongle não respondeu a tempo.');
  return r.replace('>','')}
// junta as linhas da resposta e devolve os bytes a partir de 62xxxx
function bytes(txt,pid){
  const ls=txt.toUpperCase().split(/[\r\n]+/).map(x=>x.replace(/\s/g,'')).filter(Boolean);
  const m=ls.filter(x=>/^[0-9A-F]:[0-9A-F]+$/.test(x));let h,n=null;
  if(m.length){const c=ls.find(x=>/^[0-9A-F]{3}$/.test(x));n=c?parseInt(c,16):null;
    if(m.some((x,i)=>parseInt(x[0],16)!==i%16))return null;h=m.map(x=>x.slice(2)).join('')}
  else h=ls.find(x=>x.startsWith('62'+pid))||'';
  if(!h.startsWith('62'+pid))return null;
  if(n!=null){if(h.length<n*2)return null;h=h.slice(0,n*2)}
  return (h.slice(6).match(/../g)||[]).map(x=>parseInt(x,16))}
const s8=v=>v>127?v-256:v,u16=(b,i)=>b[i]*256+b[i+1],s16=(b,i)=>{const v=u16(b,i);return v>32767?v-65536:v},u32=(b,i)=>((b[i]<<24)>>>0)+(b[i+1]<<16)+(b[i+2]<<8)+b[i+3];
async function pede(pid,min){for(let k=0;k<2;k++){const r=await cmd('22'+pid,8000),b=bytes(r,pid);if(b&&b.length>=min)return b;
    if(/UNABLE|NO ?DATA|CAN ?ERROR/i.test(r)&&k)throw new Erro('O dongle funciona, mas o carro não respondeu. Liga o carro (botão Power) ou põe-no a carregar e tenta outra vez.')}
  throw new Erro('O carro respondeu de forma incompleta. Alguns dongles genéricos não conseguem ler respostas longas. Tenta outra vez; se continuar, copia os detalhes técnicos e envia-mos.')}
async function iniciar(){
  try{await cmd('ATZ',4000)}catch(e){await cmd('ATI',4000)}
  for(const c of ['ATE0','ATL0','ATS0','ATH0','ATCAF1','ATAT1','ATSP6'])await cmd(c);
  await cmd('ATSTFF')}
async function alvo(h,r){await cmd('ATSH'+h);await cmd('ATCRA'+r)}
async function ler(comKm){return CK()==='ford'?lerFord(comKm):lerKia(comKm)}
async function lerKia(comKm){
  let km=last?last.km:null;
  if(comKm){km=null;try{await alvo('7C6','7CE');const o=bytes(await cmd('22B002',6000),'B002');if(o&&o.length>=9){const v=(o[6]<<16)+(o[7]<<8)+o[8];if(v>0&&v<1e6)km=v}}catch(e){if(!link)throw e}}
  if(comKm)await alvo('7E4','7EC');
  const a=await pede('0101',46),b=await pede('0105',32);
  // contadores desde novo (OBDb, Niro e Kona): n.º de cargas lentas e rápidas e kWh de cada; alguns carros não respondem
  let cg=last?last.cg:undefined;
  if(comKm){cg=null;try{const c=bytes(await cmd('220111',6000),'0111');if(c&&c.length>=20){const q={na:u32(c,4),nd:u32(c,8),ka:u32(c,12),kd:u32(c,16)};if(q.na<1e5&&q.nd<1e5&&q.ka<1e6&&q.kd<1e6&&q.na+q.nd>0)cg=q}}catch(e){if(!link)throw e}}
  // tensão de cada uma das 98 células (só ao ligar): 32 por página e as duas últimas na 0105
  let cel=null;
  if(comKm&&b.length>=36){const v=[];for(const p of ['0102','0103','0104']){const c=await opc(p,36);if(!c)break;v.push(...c.slice(4,36))}
    v.push(b[34],b[35]);if(v.length===98&&v.every(q=>q>=100&&q<=225))cel=v}
  const ok=a[23]>0&&a[25]>0,md=[16,17,18,19].map(i=>s8(a[i])); // com o carro a dormir estes valores vêm a zero
  const x={t:Date.now(),cg,cel,soc:b[31]/2,soh:u16(b,25)/10,htr:s8(b[23]),lim:u16(b,16)>0&&u16(b,16)<3e4?u16(b,16)/100:null,det:b[27]>=1&&b[27]<=98&&b[25]+b[26]?b[27]:null,kw:-(s16(a,10)/10)*(u16(a,12)/10)/1000,v:u16(a,12)/10,amp:-s16(a,10)/10,socr:ok?a[4]/2:null,tx:ok?Math.max(...md):null,tn:ok?Math.min(...md):null,cd:ok?(a[23]-a[25])/50:null,clo:ok?{n:a[26],v:a[25]/50}:null,chi:ok?{n:a[24],v:a[23]/50}:null,v12:a[29]?a[29]/10:null,iso:ok&&a.length>58?u16(a,57):null,cec:u32(a,38)/10,ced:u32(a,42)/10,ahc:ok?u32(a,30)/10:null,ahd:ok?u32(a,34)/10:null,dc:!!(a[9]&64),km};
  if(!(x.soc>=0&&x.soc<=100)||!(x.v>200&&x.v<450))throw new Erro('Os valores lidos não fazem sentido para o e-Niro. Copia os detalhes técnicos e envia-mos.');
  return x}
// Ford Explorer EV (plataforma MEB da VW): endereços de 29 bits; perfil MEB do WiCAN e do evDash
async function alvoFord(e){await cmd('ATSP7');await cmd('ATCP17');await cmd('ATSHFC'+e);await cmd('ATCRA17FE'+e)}
async function opc(pid,min){try{const c=bytes(await cmd('22'+pid,4000),pid);return c&&c.length>=min?c:null}catch(e){if(!link)throw e;return null}}
async function lerFord(comKm){
  let ex=last?last.ex:null;
  let km=last?last.km:null;
  if(comKm){km=null;cap=null;
    try{await cmd('ATSP6');await alvo('710','77A');const c=bytes(await cmd('222AB2',6000),'2AB2');if(c&&c.length>=2){const v=u16(c,0)*.05;if(v>30&&v<100)cap=v}}catch(e){if(!link)throw e}
    try{await alvoFord('0076');const o=bytes(await cmd('22295A',6000),'295A');if(o&&o.length>=3){const v=(o[0]<<16)+(o[1]<<8)+o[2];if(v>0&&v<1e6)km=v}}catch(e){if(!link)throw e}
    ex={};await alvoFord('00B9');const d=await opc('465D',2);if(d&&u16(d,0)/512>8)ex.v12=u16(d,0)/512;
    await alvoFord('007B');for(const c of ['ATFCSH17FC007B','ATFCSD300000','ATFCSM1'])await cmd(c);
    const e=await opc('1E32',16);await cmd('ATFCSM0');if(e){ex.cec=u32(e,8)/8583.07;ex.ced=Math.abs(u32(e,12)|0)/8583.07}}
  const s=await pede('028C',1),v=await pede('1E3B',2),i=await pede('1E3D',4),t=await pede('2A0B',1);
  const t1=await opc('1E0F',2),t2=await opc('1E0E',2),c1=await opc('1E34',4),c2=await opc('1E33',4);
  const V=u16(v,0)/4,tm_=t[0]/2-40,soc=Math.max(0,Math.min(100,s[0]*.4435-6.4)),x={t:Date.now(),soc,soh:null,cap,kw:(u32(i,0)-150000)/100*V/1000,v:V,amp:(u32(i,0)-150000)/100,socr:s[0]/2.5,tx:t2?s16(t2,0)/64:tm_,tn:t1?s16(t1,0)/64:tm_,cd:c1&&c2?(u16(c2,0)-u16(c1,0))/4096:null,clo:c1&&{n:u16(c1,2),v:u16(c1,0)/4096},chi:c2&&{n:u16(c2,2),v:u16(c2,0)/4096},ex,v12:ex&&ex.v12,ecT:ex&&ex.cec,ced:ex&&ex.ced,cec:null,dc:false,km};
  x.dc=x.kw>12;
  if(!(V>200&&V<500))throw new Erro('Os valores lidos não fazem sentido para o Ford. Copia os detalhes técnicos e envia-mos.');
  return x}
// ---- assistente de carga
const vk=()=>Q&&Q.XV[CK()]||{kwh:CK()==='ford'?77:64,dc:[[0,60],[100,20]]};
// horas para ir de a% a b%: em DC segue a curva típica do carro acertada pela potência lida agora
function horas(a,b,x){const V=vk();if(!(x.kw>.5)||b<=a)return 0;if(!x.dc||!Q)return V.kwh*(b-a)/100/x.kw;
  const lim=Math.max(mxp,x.kw),r=Math.max(.3,Math.min(1.2,x.kw/Math.min(Q.curva(V.dc,x.soc),lim)));let h=0;
  for(let s=a;s<b;s+=1){const d=Math.min(1,b-s);h+=V.kwh*d/100/Math.max(1,Math.min(Q.curva(V.dc,s+d/2),lim)*r)}return h}
// a mesma energia (10 %) noutro posto rápido igual, com a bateria entre 20 e 50 %
function noutro(x){const V=vk();if(!Q)return 0;const lim=Math.max(mxp,x.kw);let p=0;for(let s=20;s<50;s+=5)p+=Math.min(Q.curva(V.dc,s),lim)/6;return V.kwh*.1/p}
const mi=h=>{const m=Math.max(1,Math.round(h*60));return m<60?m+' min':Math.floor(m/60)+' h '+String(m%60).padStart(2,'0')};
function toca(){try{if(navigator.vibrate)navigator.vibrate([400,200,400,200,400]);if(som){for(let k=0;k<4;k++){const o=som.createOscillator(),g=som.createGain();o.frequency.value=880;g.gain.value=.3;o.connect(g).connect(som.destination);o.start(som.currentTime+k*.5);o.stop(som.currentTime+k*.5+.3)}}}catch(e){}}
function alerta(k,t){$('xoba').textContent=t;$('xoba').hidden=false;if(!avisado[k]){avisado[k]=1;toca()}}
function assiste(x){
  const on=x.kw>.5;if(!on){$('xobn').textContent='';return}
  if(x.dc)mxp=Math.max(mxp,x.kw);const al=D.alvo;
  $('xobn').textContent=x.soc<al?`Chega aos ${al} % daqui a cerca de ${mi(horas(x.soc,al,x))}.`:'';
  let dez=0,out=0;if(x.dc&&x.soc>=30&&x.soc<=90&&Q){dez=horas(x.soc,x.soc+10,x);out=noutro(x)}
  mal=dez&&dez>=2*out?mal+1:0;
  const extra=dez>out?` Mais 10 % aqui demoram cerca de ${mi(dez)}; a mesma energia noutro posto igual, com a bateria mais baixa, cerca de ${mi(out)}. Poupas ${mi(dez-out)}.`:'';
  if(x.soc>=al)alerta('alvo',`🔔 Chegou aos ${pt(x.soc,0)} %. Podes parar.${extra}`);
  else if(D.comp&&mal>=3)alerta('comp',`🔔 A carga abrandou para ${pt(x.kw,0)} kW: já compensa parar, se tiveres bateria para chegar.${extra}`);
  else $('xoba').hidden=true}
async function ecra(on){try{if(on&&!lock&&navigator.wakeLock&&!document.hidden){lock=await navigator.wakeLock.request('screen');lock.addEventListener('release',()=>{lock=null})}else if(!on&&lock){await lock.release();lock=null}}catch(e){lock=null}}
// ---- saúde da bateria do Kia: uma leitura por dia, guardada com os outros dados do site
const dia=()=>{const d=new Date();return new Date(d-d.getTimezoneOffset()*6e4).toISOString().slice(0,10)};
function guardaSaude(x){if(!Q||CK()!=='kia'||!(x.soh>40&&x.soh<=100))return;const L=Array.isArray(Q.S.soh)?Q.S.soh:(Q.S.soh=[]),d=dia();let e=L.find(q=>q.d===d);
  const g=x.cg,novo=g&&!(e&&e.cg&&['na','nd','ka','kd'].every(k=>e.cg[k]===g[k]));
  if(e&&e.soh===x.soh&&!novo)return;if(!e){e={d};L.push(e);L.sort((a,b)=>a.d<b.d?-1:1)}e.soh=x.soh;if(x.km)e.km=x.km;if(g)e.cg=g;Q.sv();graf()}
// cargas rápidas e lentas desde novo: a última leitura guardada, também sem o dongle ligado
function cargas(){const el=$('xobct'),su=$('xobcs');su.textContent='';
  const e=CK()==='kia'&&(Q&&Array.isArray(Q.S.soh)?Q.S.soh:[]).filter(q=>q&&q.cg).pop();$('xobcd').hidden=!e;if(!e)return; // o e-Niro de 2019 do João não os dá
  const c={};['na','nd','ka','kd'].forEach(k=>c[k]=+e.cg[k]||0);const n=v=>v.toLocaleString('pt-PT'),t=c.ka+c.kd;
  su.textContent=n(c.nd)+(c.nd===1?' rápido · ':' rápidos · ')+n(c.na)+(c.na===1?' lento':' lentos');
  el.innerHTML='<table><tr><th></th><th>Vezes</th><th>Energia</th></tr><tr><td>Rápidos (DC)</td><td>'+n(c.nd)+'</td><td>'+n(c.kd)+' kWh</td></tr><tr><td>Lentos (AC)</td><td>'+n(c.na)+'</td><td>'+n(c.ka)+' kWh</td></tr></table><small>'+(t?'Os rápidos são '+pt(c.kd/t*100,0)+' % da energia. ':'')+'Contados pelo carro desde novo. Leitura de '+String(e.d).slice(0,10).split('-').reverse().map(v=>+v?v:'').join('/')+'.</small>'}

// diferença entre células: um ponto por ligação ao carro (ligações com menos de 10 min contam como a mesma)
// cores: a Hyundai reprova o Kona 2019-2020 a partir de 0,10 V (NHTSA MC-10176179); 50 mV = começo do desequilíbrio (Midtronics, Generational)
// a gastar/carregar com força ou abaixo de 20 % a diferença cresce: aí não passa de «atenção»
const NV={b:'bom',a:'atenção',m:'mau'},esf=(soc,kw)=>Math.abs(kw)>10||soc<20,nivel=(mv,soc,kw)=>{mv=Math.round(mv);return mv<50?'b':mv<100||esf(soc,kw)?'a':'m'};
const selo=(mv,soc,kw)=>{const n=nivel(mv,soc,kw);return `<span class="xosl xos${n}">${mv<1&&CK()==='kia'?'menos de 20':pt(mv,0)} mV · ${NV[n]}</span>`};
// o Kia só dá passos de 20 mV; com a tensão a passar por vários passos, a média das diferenças aproxima-se do valor real
let CM=null;const media=()=>CM&&CK()==='kia'&&CM.n>=20&&CM.v.size>=3?CM.s/CM.n:null,ultCel=()=>(Q&&Array.isArray(Q.S.cel)?Q.S.cel:[]).filter(e=>e&&e.k===CK()).pop();
const ptoCel=x=>({mv:Math.round(x.cd*1000),soc:Math.round(x.soc),kw:Math.round(x.kw*10)/10,...(x.cd>0&&x.clo&&x.chi?{lo:x.clo.n,hi:x.chi.n}:{})});
// cada leitura (5 em 5 s) fica só na memória; no histórico guarda-se um ponto por ligação, com o pico
function somaCel(x){if(x.cd==null||!x.chi||!(x.cd>=0&&x.cd<2))return;const m=CM=CM||{n:0,s:0,v:new Set(),h:[]},d=x.cd*1000;m.n++;m.s+=d;m.v.add(x.chi.v);m.h.push([x.t,d]);
  if(m.h.length>600)m.h=m.h.reduce((a,q,i)=>(i%2?a[a.length-1][1]=Math.max(a[a.length-1][1],q[1]):a.push(q),a),[]);
  const u=ultCel();if(u){let g=false;if(d>=u.mv+2){Object.assign(u,ptoCel(x));g=true}if(m.n%20===0&&media()!=null){u.md=Math.round(m.s/m.n*10)/10;g=true}if(g)Q.sv()}
  if($('xobed').open)celulas()}
// 220105 b28-29 (×2 Wh) só traz a energia que resta nos carros de 2023+; no e-Niro de 2019 esses bytes são a saúde da melhor célula (1000 = 100 %); b27 = n.º da célula mais gasta
function guardaCel(x){if(!Q||x.cd==null||!(x.cd>=0&&x.cd<2))return;const L=Array.isArray(Q.S.cel)?Q.S.cel:(Q.S.cel=[]),k=CK(),u=L.filter(e=>e&&e.k===k).pop();
  const e={k,t:x.t,...ptoCel(x)};if(u&&x.t-u.t<6e4){if(e.mv>=u.mv){delete u.lo;delete u.hi;Object.assign(u,e)}}else L.push(e);
  if(L.length>400)L.splice(0,L.length-400);if(x.cel)Q.S.celv={t:x.t,v:x.cel};Q.sv();celulas()}
function celulas(){const el=$('xobce'),k=CK(),L=(Q&&Array.isArray(Q.S.cel)?Q.S.cel:[]).filter(e=>e&&e.k===k&&+e.t>0&&+e.mv>=0).map(e=>({t:+e.t,mv:+e.mv,soc:+e.soc||0,kw:+e.kw||0,lo:+e.lo||0,hi:+e.hi||0,md:e.md==null?null:+e.md})).slice(-60);
  if(!L.length){el.innerHTML='<p>Ainda não há leituras. Fica guardado um ponto de cada vez que ligares o dongle ao carro.</p>';return}
  const W=400,H=170,dt=t=>new Date(t).toLocaleDateString('pt-PT',{day:'2-digit',month:'2-digit',year:'2-digit'}),hr=t=>new Date(t).toLocaleTimeString('pt-PT',{hour:'2-digit',minute:'2-digit'}),es=e=>e.kw>.5?'a carregar':e.kw<-.5?'a gastar':'parado';
  let s='';if(CM&&CM.h.length>1){const B=CM.h,t0=B[0][0],t1=B[B.length-1][0]||t0+1,px=Math.max(...B.map(q=>q[1])),hi=Math.max(60,Math.ceil(px/50)*50+10),X_=t=>44+(t-t0)/Math.max(1,t1-t0)*(W-64),Y=v=>14+(hi-v)/hi*(H-44);
    s=`<p><b>Nesta ligação (mV)</b></p><svg class="xobg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Diferença entre células desde que ligaste o dongle">`+[0,50,100].filter(v=>v<hi).map(v=>`<line class="${v===50?'xola':v?'xolm':''}" x1="44" x2="${W-14}" y1="${Y(v)}" y2="${Y(v)}"/><text x="38" y="${Y(v)+4}" text-anchor="end">${v}</text>`).join('')+`<path d="M${B.map((q,i)=>(i?'H'+X_(q[0]).toFixed(1)+'V':X_(q[0]).toFixed(1)+' ')+Y(q[1]).toFixed(1)).join('')}"/><text x="44" y="${H-6}">${hr(t0)}</text><text x="${W-14}" y="${H-6}" text-anchor="end">${hr(t1)}</text></svg><p>Agora: ${pt(B[B.length-1][1],0)} mV. Pico: ${pt(px,0)} mV.</p>`}
  if(L.length>1){const hi=Math.max(120,Math.ceil(Math.max(...L.map(e=>e.mv))/50)*50),X_=i=>44+i/(L.length-1)*(W-64),Y=v=>14+(hi-v)/hi*(H-44);
    s+=`<p><b>Pico de cada ligação (mV)</b></p><svg class="xobg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Diferença de tensão entre células em cada leitura">`+[0,50,100].map(v=>`<line class="${v===50?'xola':v?'xolm':''}" x1="44" x2="${W-14}" y1="${Y(v)}" y2="${Y(v)}"/><text x="38" y="${Y(v)+4}" text-anchor="end">${pt(v,0)}</text>`).join('')+`<path d="M${L.map((e,i)=>X_(i).toFixed(1)+' '+Y(e.mv).toFixed(1)).join('L')}"/>`+L.map((e,i)=>`<circle class="xoc${nivel(e.mv,e.soc,e.kw)}" cx="${X_(i).toFixed(1)}" cy="${Y(e.mv).toFixed(1)}" r="5"><title>${dt(e.t)} ${hr(e.t)}: ${e.mv} mV, bateria a ${e.soc} %, ${es(e)}</title></circle>`).join('')+`<text x="44" y="${H-6}">${dt(L[0].t)}</text><text x="${W-14}" y="${H-6}" text-anchor="end">${dt(L[L.length-1].t)}</text></svg>`}
  else s+='<p>O gráfico da evolução aparece a partir da segunda ligação.</p>';
  s+='<table><tr><th>Ligação</th><th>Pico</th><th>Baixa / alta</th><th>Bateria</th></tr>'+L.slice(-6).reverse().map(e=>`<tr><td>${dt(e.t)} ${hr(e.t)}</td><td>${selo(e.mv,e.soc,e.kw)}${e.md==null?'':'<br><small>média '+pt(e.md,1)+' mV</small>'}</td><td>${e.lo?'nº '+e.lo+' / nº '+e.hi:'—'}</td><td>${e.soc} %${es(e)==='parado'?'':', '+es(e)}</td></tr>`).join('')+'</table>';
  const C=k==='kia'&&Q.S.celv,v=C&&Array.isArray(C.v)&&C.v.length===98?C.v.map(Number):null;
  if(v){const a=Math.min(...v),b=Math.max(...v),lo=a-1,hi=Math.max(b+1,a+3),X_=i=>50+i/97*(W-68),Y=q=>14+(hi-q)/(hi-lo)*(H-44),qs=q=>{const n=v.map((z,i)=>z===q?i+1:0).filter(Boolean);return n.length===1?'célula '+n[0]:n.length<=4?'células '+n.join(', '):n.length+' células'},G=[];for(let q=lo;q<=hi;q+=Math.ceil((hi-lo)/5))G.push(q);
    s+=`<p><b>Cada célula na última leitura (V)</b></p><svg class="xobg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Tensão de cada uma das 98 células">`+G.map(q=>`<line x1="50" x2="${W-14}" y1="${Y(q)}" y2="${Y(q)}"/><text x="44" y="${Y(q)+4}" text-anchor="end">${pt(q/50,2)}</text>`).join('')+v.map((q,i)=>`<circle cx="${X_(i).toFixed(1)}" cy="${Y(q).toFixed(1)}" r="2.6" style="stroke-width:.5"><title>Célula ${i+1}: ${pt(q/50,2)} V</title></circle>`).join('')+`<text x="50" y="${H-6}">célula 1</text><text x="${W-14}" y="${H-6}" text-anchor="end">98</text></svg><p>${a===b?'Todas iguais, a '+pt(a/50,2)+' V.':'Mais baixa: '+pt(a/50,2)+' V ('+qs(a)+'). Mais alta: '+pt(b/50,2)+' V ('+qs(b)+').'} <small>${dt(C.t)} ${hr(C.t)}</small></p>`}
  s+='<p><span class="xosl xosb">bom</span> abaixo de 50 mV <span class="xosl xosa">atenção</span> de 50 a 99 <span class="xosl xosm">mau</span> 100 ou mais</p>';
  el.innerHTML=s+'<small>'+(k==='kia'?'O Kia mede em passos de 20 mV: «menos de 20» quer dizer que não chega a um passo, e saltos de 20 são normais. ':'')+'Lê com o carro parado e a bateria acima de 20 %: em esforço ou com pouca carga a diferença cresce, e por isso aí não passa de «atenção».</small>'}
// ---- capacidade medida: Ah que entraram menos os que saíram entre duas leituras, por cada 100 % de carga real
// AHN = valor normal: mediana das capturas OBDb do e-Niro 2019-2022 e do Kona 64 kWh (187 a 196 Ah com 30 % ou mais entre leituras).
// Em Ah dá o mesmo a carregar e a conduzir; em kWh não (perdas dentro da bateria).
const AHN=190,DSM=30;
const leAh=()=>(Q&&Array.isArray(Q.S.cah)?Q.S.cah:[]).filter(e=>e&&['t','s','p','c','d'].every(k=>isFinite(e[k])));
function medida(){const L=leAh(),P=[];if(L.length<2)return null;const f=L[L.length-1].t-90*864e5;
  for(let j=1;j<L.length;j++)if(L[j].t>=f)for(let i=0;i<j;i++){const a=L[i],b=L[j],c=b.c-a.c,d=b.d-a.d,ds=b.s-a.s;if(Math.abs(ds)<DSM||c<0||d<0||c+d>400)continue;const ah=(c-d)/ds*100;if(ah>90&&ah<230)P.push({ah,ds:Math.abs(ds),t:b.t})}
  if(!P.length)return null;P.sort((a,b)=>b.ds-a.ds||b.t-a.t);const T=P.slice(0,5).map(q=>q.ah).sort((a,b)=>a-b),m=T.length>>1,ah=T.length%2?T[m]:(T[m-1]+T[m])/2;
  return{ah,pc:ah/AHN*100,kwh:64*ah/AHN,ds:P[0].ds,n:P.length}}
function guardaAh(x){if(!Q||CK()!=='kia'||x.socr==null||!(x.ahc>0&&x.ahd>0))return;const L=Q.S.cah=leAh(),u=L[L.length-1];
  if(u&&x.t-u.t<6*36e5&&Math.abs(x.socr-u.s)<5)return;
  L.push({t:x.t,s:x.socr,p:x.soc,c:x.ahc,d:x.ahd});if(L.length>120)L.splice(0,L.length-120);
  const m=medida(),e=m&&(Q.S.soh||[]).find(q=>q&&q.d===dia());if(e)e.cm=Math.round(m.kwh*10)/10;Q.sv();graf()}
function textoCap(){const m=medida(),L=leAh(),u=L[L.length-1];let s='<h4>Capacidade medida</h4>';
  if(m)s+=`<p><b>Cerca de ${pt(m.kwh,0)} kWh</b>, ${pt(m.pc,0)} % do normal para uma bateria de 64 kWh. Margem de ±3 %.</p><p>Medida em leituras com ${pt(m.ds,0)} % de carga de diferença.</p>`;
  else if(!u)s+='<p>Ainda não há leituras. Liga o dongle uma vez com a bateria alta e outra com ela baixa.</p>';
  else{const b=u.p-33,c=u.p+33;s+=`<p>Falta uma leitura. A última foi com ${pt(u.p,0)} %. Volta a ligar o dongle, nos próximos dias, com ${[b>=5?'menos de '+pt(b,0)+' %':'',c<=100?'mais de '+pt(c,0)+' %':''].filter(Boolean).join(' ou ')}.</p>`}
  return s+'<small>Conta a carga que entrou e saiu da bateria entre duas leituras. Usa a percentagem do próprio carro, por isso serve para acompanhar mudanças ao longo do tempo e não substitui um teste de oficina.</small>'}
function graf(){const L=(Q&&Array.isArray(Q.S.soh)?Q.S.soh:[]).filter(e=>e&&/^\d{4}-\d\d-\d\d$/.test(e.d)&&e.soh>0),el=$('xobg');
  if(!L.length){el.innerHTML=textoCap()+'<p>Ainda não há leituras. Cada vez que ligares o dongle ao Kia fica guardada uma por dia.</p>';return}
  const M=new Map();L.forEach(e=>{const k=e.d.slice(0,7),m=M.get(k)||{k,n:0,s:0};m.n++;m.s+=+e.soh;if(e.km)m.km=+e.km;if(e.cm>0)m.cap=+e.cm;M.set(k,m)});
  const R=[...M.values()].map(m=>({...m,v:m.s/m.n,x:+m.k.slice(0,4)*12+ +m.k.slice(5)-1})),mn=k=>k.slice(5)+'/'+k.slice(0,4);
  let s='';if(R.length>1){const W=400,Hh=170,x0=R[0].x,x1=R[R.length-1].x,lo=Math.min(95,Math.floor((Math.min(...R.map(m=>m.v))-1)/5)*5),X_=m=>44+(m.x-x0)/(x1-x0)*(W-64),Y=v=>14+(100-v)/(100-lo)*(Hh-44);
    s=`<svg class="xobg" viewBox="0 0 ${W} ${Hh}" role="img" aria-label="Saúde da bateria do Kia por mês">`+[100,(100+lo)/2,lo].map(v=>`<line x1="44" x2="${W-14}" y1="${Y(v)}" y2="${Y(v)}"/><text x="38" y="${Y(v)+4}" text-anchor="end">${pt(v,v%1?1:0)} %</text>`).join('')+`<path d="M${R.map(m=>X_(m).toFixed(1)+' '+Y(m.v).toFixed(1)).join('L')}"/>`+R.map(m=>`<circle cx="${X_(m).toFixed(1)}" cy="${Y(m.v).toFixed(1)}" r="4.5"><title>${mn(m.k)}: ${pt(m.v,1)} %</title></circle>`).join('')+`<text x="44" y="${Hh-6}">${mn(R[0].k)}</text><text x="${W-14}" y="${Hh-6}" text-anchor="end">${mn(R[R.length-1].k)}</text></svg>`}
  else s='<p>O gráfico aparece quando houver leituras em dois meses.</p>';
  el.innerHTML=s+'<table><tr><th>Mês</th><th>Saúde</th><th>km</th><th>Capacidade medida</th></tr>'+R.slice().reverse().map(m=>`<tr><td>${mn(m.k)}</td><td>${pt(m.v,1)} %</td><td>${m.km?m.km.toLocaleString('pt-PT'):'—'}</td><td>${m.cap?pt(m.cap,1)+' kWh':'—'}</td></tr>`).join('')+'</table><small>A saúde é o valor que o próprio carro calcula.</small>'+textoCap()}
// ---- termómetro: potência que o Kia de 64 kWh aceita em carga rápida, pelo módulo mais frio
// [até °C, kW, cor]: InsideEVs Forum (18/25/40/56/>70 kW) e evDash CarKiaEniro.cpp (40/60/90/120/200 A; 180 A a partir de 35 °C)
const TK=[[0,18,'#c62828','muito lenta'],[4,25,'#c62828','muito lenta'],[14,40,'#d9730d','lenta'],[24,55,'#c79a00','quase no máximo'],[34,75,'#1a7f37','no máximo'],[99,70,'#1a7f37','quase no máximo']];
function termo(x){if(x.tn==null||!isFinite(x.tn))return'';const kia=CK()==='kia',a=-10,b=45,X_=t=>30+(Math.max(a,Math.min(b,t))-a)/(b-a)*350,q=kia?TK.find(z=>Math.round(x.tn)<=z[0]):null,cor=q?q[2]:'#4a7fa5';
  let s=`<svg viewBox="0 0 400 ${kia?64:46}" role="img" aria-label="Módulo mais frio a ${pt(x.tn,0)} graus${q?', carga rápida até cerca de '+q[1]+' kW':''}"><rect class="xotv" x="20" y="9" width="366" height="12" rx="6"/><rect x="14" y="9" width="${(X_(x.tn)-14).toFixed(1)}" height="12" rx="6" fill="${cor}"/><circle cx="15" cy="15" r="13" fill="${cor}"/>`+[0,5,15,25,35].map(t=>`<text x="${X_(t).toFixed(1)}" y="40" text-anchor="middle">${t}°</text>`).join('');
  if(!q)return s+'</svg><small>Ainda não encontrei dados fiáveis da velocidade de carga do Ford por temperatura.</small>';
  let p=a;TK.forEach((z,i)=>{const e=i===TK.length-1?b:z[0]===0?0:z[0]+1;s+=`<rect x="${(X_(p)+1).toFixed(1)}" y="46" width="${(X_(e)-X_(p)-2).toFixed(1)}" height="16" rx="3" fill="${z[2]}"/><text class="xotk" x="${((X_(p)+X_(e))/2).toFixed(1)}" y="58" text-anchor="middle">${z[1]}</text>`;p=e});
  const c=EVX.obd.curva(vk().dc,x.soc);
  return s+`</svg><p><i style="background:${cor}"></i><span>Carga rápida <b>${q[3]}</b>: até cerca de ${q[1]} kW${c<q[1]-3?', mas com a bateria a '+pt(x.soc,0)+' % já só até '+pt(c,0)+' kW':''}. <em>estimado</em></span></p>`+
  // 220105 b16-17: varia com a temperatura e a carga, mas chega a 170 kW (o e-Niro carrega a ~77): limite para picos curtos. No 220101 b5-6 vem 0 ou 42,14 fixo
  (x.lim==null?'':`<p><i style="background:var(--line)"></i><span>Limite que o carro dá agora: <b>${pt(x.lim,0)} kW</b>. <em class="r">valor real</em></span></p><small>O valor real parece ser o máximo para picos curtos, como travar com regeneração. Num posto rápido, conta com o estimado.</small>`)}
// ---- isolamento (220101 b57-58, kΩ). O e-Niro de 2019 só mede até 1000
// bom acima de 900 (Hyundai, Kona 2019-2020, NHTSA MC-10176179); mau abaixo de 206 = 500 Ω/V (UN R100) × 411 V (98 células cheias)
function isola(x){const v=x.iso,h=CK()!=='kia';$('xo-il').hidden=$('xo-is').hidden=h;const n=h||v==null?null:v>900?'b':v>=206?'a':'m';
  $('xo-is').innerHTML=n?`<span class="xosl xos${n}">${v===1000||v===3000?v+' kΩ ou mais':v+' kΩ'} · ${NV[n]}</span>`:'—';
  $('xo-ia').innerHTML=n==='m'?'<p class="xoia"><b>Isolamento abaixo do mínimo de segurança.</b> Não toques em cabos laranja nem em peças de alta tensão, não carregues o carro e fala já com a assistência da Kia. Se o carro mostrar um aviso, para em segurança e pede reboque.</p>':n==='a'?'<p>Isolamento abaixo do que a Hyundai aceita no Kona Electric de 2019 e 2020 (900 kΩ). Repete a leitura noutro dia; se continuar, pede à Kia para verificar.</p>':''}
// ---- aquecimento (220105 b23 = sensor do aquecedor, °C). Nos carros com aquecedor acompanha os módulos e sobe acima deles a aquecer;
// nas capturas do e-Niro de 2019 está sempre em 30, com módulos de 18 a 42 °C: valor de enchimento, sem sensor
function aquece(x){const h=CK()!=='kia',t=x.htr;$('xo-hl').hidden=$('xo-ht').hidden=$('xo-hn').hidden=h;if(h)return;
  const n=x.tn==null||t==null;let v='sem leitura',o='Sem leitura não quer dizer que o carro não tenha aquecimento.';
  if(!n&&t===30&&(x.tx<27||x.tn>33)){v='sem sinal de aquecedor';o='O carro dá sempre 30 °C no sensor do aquecedor, mesmo com a bateria a outra temperatura. É um forte sinal de que não tem aquecedor, mas só a Kia o confirma pelo número de chassis.'}
  else if(!n&&t===30){v='por confirmar';o='O sensor do aquecedor marca 30 °C, quase o mesmo que a bateria. Repete a leitura com a bateria mais fria.'}
  // o e-Niro real do João deu −48 (23/12): muito abaixo dos módulos não é temperatura, é sensor em falta
  else if(!n&&t<x.tn-12){v='desligado · '+t+' °C';o='O carro só dá a temperatura do aquecedor, não se está ligado. '+t+' °C não é uma temperatura possível com a bateria a '+pt(x.tn,0)+' °C: deve querer dizer que não há sensor. Se subir num carregamento rápido com a bateria fria, há aquecedor.'} // o João pediu para deixar o valor à vista (23/12)
  else if(!n&&t===0&&x.tn>5){}
  else if(!n&&t>x.tx+6){v='a aquecer · '+t+' °C';o='O aquecedor está mais quente do que a bateria.'}
  else if(!n){v='desligado · '+t+' °C';o='O sensor do aquecedor responde, por isso o carro deve ter aquecimento da bateria.'}
  $('xo-ht').textContent=v;$('xo-hn').textContent='Aquecimento: '+o}
// ---- ecrã
function vista(){cargas();const s=D.s,f=D.f;$('xobk').value=CK();$('xobk').disabled=!!link||!!busy||!!s||!!f;$('xobz').value=D.alvo;$('xobw').checked=!!D.comp;$('xobc').hidden=!!link||!!busy;$('xobr').hidden=!link||!last;$('xobi').hidden=!!s||!!f;$('xobf').hidden=!s;$('xobe').hidden=!f;
  if(last){$('xo-soc').textContent=pt(last.soc,1)+' %';{const c=CK()==='ford'?last.cap||vk().kwh:vk().kwh*(last.soh>50?last.soh:100)/100;$('xo-kr').textContent='cerca de '+pt(c*last.soc/100,0)+' kWh'}{const k=CK()==='kia',m=k?medida():null;$('xo-cpl').hidden=$('xo-cp').hidden=!k;$('xo-cp').textContent=m?pt(m.kwh,0)+' kWh · '+pt(m.pc,0)+' %':'falta uma leitura'}$('xo-kl').textContent=last.kw>=.1?'Velocidade de carga':last.kw<=-.1?'A gastar':'Potência';$('xo-kw').textContent=Math.abs(last.kw)<.1?'0 kW':pt(Math.abs(last.kw),1)+' kW';{const T=(i,v,d,u)=>$(i).textContent=v==null||!isFinite(v)?'—':pt(v,d)+u;$('xo-tt').innerHTML=termo(last);$('xo-t').textContent=last.tn==null?'—':'mín. '+pt(last.tn,0)+' · máx. '+pt(last.tx,0)+' °C';T('xo-sr',last.socr,1,' %');T('xo-v',last.v,1,' V');T('xo-a',last.amp==null?null:Math.abs(last.amp),1,' A'+(last.amp>.05?' a carregar':last.amp<-.05?' a gastar':''));$('xo-cd').innerHTML=last.cd==null?'—':selo(last.cd*1000,last.soc,last.kw);{const c=q=>!q||!q.v?'—':'nº '+q.n+' · '+pt(q.v,CK()==='ford'?3:2)+' V',ig=last.cd===0,md=media();$('xo-ml').hidden=$('xo-cm').hidden=CK()==='ford';$('xo-cm').textContent=md==null?'ainda a medir':pt(md,1)+' mV';$('xo-cl').textContent=ig?'sem diferença visível':c(last.clo);$('xo-ch').textContent=ig?'sem diferença visível':c(last.chi)};T('xo-ec',last.cec==null?last.ecT:last.cec,0,' kWh');T('xo-ed',last.ced,0,' kWh');T('xo-12',last.v12,1,' V');isola(last);aquece(last);$('xo-dl').hidden=$('xo-dt').hidden=CK()!=='kia';$('xo-dt').textContent=last.det?'nº '+last.det+' · saúde '+pt(last.soh,1)+' %':'o carro não indica'}$('xo-sl').textContent=CK()==='ford'?'Capacidade útil':'Saúde da bateria';$('xo-soh').textContent=CK()==='ford'?(last.cap?pt(last.cap,1)+' kWh':'—'):pt(last.soh,1)+' %';$('xo-km').textContent=last.km?last.km.toLocaleString('pt-PT')+' km':'—'}
  if(f)$('xobet').textContent=`Entraram ${pt(f.bat,1)} kWh na bateria (${pt(f.a,0)} % a ${pt(f.b,0)} %). Com as perdas, o carregador deve marcar cerca de ${pt(f.kwh,1)} kWh.`+(f.av?' '+f.av:'')}
async function ciclo(g){if(g!==gen||!link||!$('xobd').open)return;
  if(!busy){try{busy=true;last=await ler(false);if(g===gen){somaCel(last);if(D.s){D.s.mx=Math.max(D.s.mx||0,last.kw);if(last.dc)D.s.dc=true;save()}assiste(last);ecra(last.kw>.5);guardaSaude(last);guardaAh(last);say('Ligado ao carro. Os valores atualizam sozinhos.')}}catch(e){if(g===gen&&link)say(e.message)}finally{busy=false;vista()}}
  if(g===gen)tm=setTimeout(()=>ciclo(g),5000)}
async function ligar(ble){
  if(busy)return;const g=++gen;last=null;CM=null;clearTimeout(tm);$('xoba').hidden=true;try{som=som||new AudioContext();som.resume()}catch(e){}
  try{
    if(link){const l=link;link=null;await l.close()}
    let L;
    if(ble){if(!navigator.bluetooth)throw new Erro('Este browser não consegue ligar-se a dongles. Abre o site no Chrome do telemóvel Android.');
      const d=await navigator.bluetooth.requestDevice({acceptAllDevices:true,optionalServices:SV});busy=true;vista();say('A ligar ao dongle…');log('LE: '+(d.name||'sem nome'));L=await abrirBLE(d)}
    else{if(!navigator.serial)throw new Erro(navigator.bluetooth?'Este browser só suporta Bluetooth LE. Atualiza o Chrome do telemóvel ou usa o outro botão.':'Este browser não consegue ligar-se a dongles. Abre o site no Chrome do telemóvel Android.');
      const ps=await navigator.serial.getPorts(),p=ps.length===1&&!D.falhou?ps[0]:await navigator.serial.requestPort();busy=true;vista();say('A ligar ao dongle…');
      try{L=await abrirSerie(p)}catch(e){D.falhou=1;save();throw e}}
    link=L;log('ligado, Bluetooth '+L.tipo);say('Dongle ligado. A falar com o carro…');
    try{await iniciar()}catch(e){if(!ble)D.falhou=1;save();throw new Erro('Liguei-me ao aparelho, mas não responde como um dongle OBD. Confirma que escolheste o dongle certo'+(ble?'.':' ou tenta o Bluetooth LE.'))}
    last=await ler(true);delete D.falhou;save();mxp=last.dc?last.kw:0;mal=0;avisado={};assiste(last);ecra(last.kw>.5);guardaSaude(last);guardaAh(last);guardaCel(last);somaCel(last);say('Ligado ao carro. Os valores atualizam sozinhos.');busy=false;tm=setTimeout(()=>ciclo(g),5000)
  }catch(e){log('! '+e.name+': '+e.message);const l=link;link=null;if(l)await l.close();
    say(e instanceof Erro?e.message:e.name==='NotFoundError'?'Não escolheste nenhum dongle. Se ele não aparece na lista, confirma que está emparelhado (Bluetooth normal) ou tenta o outro botão.':'Não consegui ligar ao dongle. Desliga-o da ficha OBD, volta a ligá-lo, fecha outras apps que o usem e tenta outra vez. Se continuar, tenta o outro botão.')
  }finally{busy=false;vista()}}
function abrir(){if(!link){say(navigator.serial||navigator.bluetooth?'':'Este browser não consegue ligar-se a dongles. Abre o site no Chrome do telemóvel Android.')}vista();if(!$('xobd').open)$('xobd').showModal();if(link){clearTimeout(tm);ciclo(gen)}}
const fechar=()=>$('xobd').close(),muda=(el,v,ev)=>{if(!el)return;el.value=v;el.dispatchEvent(new Event(ev||'change',{bubbles:true}))};
const menu=k=>{const b=document.querySelector(`#xnav button[data-m="${k}"]`);if(b&&b.getAttribute('aria-expanded')!=='true')b.click()};
$('xobs').addEventListener('click',()=>ligar(false));$('xobb').addEventListener('click',()=>ligar(true));$('xobq').addEventListener('click',fechar);
$('xoby').addEventListener('click',async()=>{try{await navigator.clipboard.writeText($('xobl').value);say('Detalhes copiados.')}catch(e){$('xobl').select()}});
$('xobu').addEventListener('click',()=>{if(!last)return;const c=$('rcar');if(c&&c.value!==CK())muda(c,CK());const v=Math.max(5,Math.min(100,Math.round(last.soc)));const r=$('rb0');if(r){r.value=v;muda(r,v,'input');muda(r,v)}fechar();menu('rt')});
$('xobi').addEventListener('click',()=>{if(!last)return;D.s={t:last.t,soc:last.soc,cec:last.cec,km:last.km,mx:last.kw,dc:last.dc};save();vista();say('Início guardado. Podes fechar o site. No fim, antes de arrancares, volta aqui, liga ao dongle e carrega em Terminar.')});
$('xobf').addEventListener('click',()=>{const s=D.s;if(!last||!s)return;const h=Math.max(.02,(last.t-s.t)/36e5),kv=CK()==='ford'?(last.cap||77):64,est=(last.soc-s.soc)*kv/100;let bat=last.cec==null?est:last.cec-s.cec,av=last.cec==null?'No Ford é uma estimativa pela percentagem.':'';
  if(last.soc<=s.soc&&!(bat>=.2)){say('A bateria não subiu desde o início. Ainda não há nada para registar.');return}
  if(s.km&&last.km&&last.km-s.km>1)av='Atenção: o carro andou desde o início, por isso confirma os kWh.';
  if(bat<=0||Math.abs(bat-est)>Math.max(3,est*.25)){if(est>0){bat=est;av='Calculei pela percentagem da bateria, porque o contador do carro não bateu certo. Confirma os kWh.'}else{say('Não consegui calcular os kWh. Regista este carregamento à mão.');return}}
  let l=CK()==='ford'?[15,10,9,6,8]:[15,12,12,6,8];try{const q=JSON.parse(localStorage.getItem('ev-x1')).loss[CK()];if(Array.isArray(q)&&q.length===5)l=q}catch(e){}
  const pw=Math.max(s.mx||0,h>.1?bat/h:0),dc=s.dc||last.dc||pw>12,p=dc?(pw<=50?l[3]:l[4]):(pw<=3.7?l[0]:l[1]);
  D.f={car:CK(),t:s.t,a:s.soc,b:last.soc,bat,kwh:Math.round(bat*(1+p/100)*10)/10,km:last.km,av};delete D.s;save();vista();say('')});
$('xobx').addEventListener('click',()=>{delete D.f;save();vista()});
const local=t=>{const d=new Date(t);return new Date(t-d.getTimezoneOffset()*6e4).toISOString().slice(0,16)};
let casa=false;
$('xobh').addEventListener('click',()=>{const f=D.f;if(!f)return;fechar();menu('xlgp');{const b=document.querySelector('.xsub[data-p=xlgp] button[data-t=reg]');if(b)b.click();const d=$('xnovo');if(d)d.open=true}setTimeout(()=>{muda($('xlgcr'),f.car||'kia');const so=$('xlgcso');if(so&&so.checked)so.click();$('xlgcd').value=local(f.t);if(f.km)$('xlgckm').value=f.km;muda($('xlgck'),f.kwh,'input');casa=true;$('xlgck').scrollIntoView({block:'center'});$('xlgck').focus()},50)});
$('xobp').addEventListener('click',()=>{say('Abre o posto no mapa e carrega em ⚡ Carreguei aqui: os kWh já aparecem preenchidos. Se a app do posto mostrar outro valor, usa esse.')});
// limpa a leitura guardada só depois de o registo ter sido aceite
const nlog=()=>{try{return (JSON.parse(localStorage.getItem('ev-x1')).log||[]).length}catch(e){return 0}};
document.addEventListener('click',e=>{const t=e.target;if(!t.closest||!D.f)return;
  if((t.closest('#xlgcs')&&casa)||(t.closest('.xlgs')&&t.closest('.xlg')&&t.closest('.xlg').dataset.obd)){const n=nlog();setTimeout(()=>{if(nlog()>n){delete D.f;casa=false;save();vista()}},0);return}
},true);
document.addEventListener('click',e=>{const t=e.target,f=D.f;if(!f||!t.closest||!t.closest('.xlgb'))return;const p=t.closest('.xp'),b=p&&p.querySelector('.xlg');
  setTimeout(()=>{if(!b||b.hidden||b.querySelector('.xlgk').value)return;muda(b.querySelector('.xlgcar'),f.car||'kia');if(f.km)b.querySelector('.xlgkm').value=f.km;muda(b.querySelector('.xlgk'),f.kwh,'input');b.dataset.obd=1},0)});
const botao=(depois)=>{if(!depois)return;const b=document.createElement('button');b.type='button';b.className='xob';b.textContent='🔋 Ler do carro';b.addEventListener('click',abrir);depois.after(b)};
botao($('rb0')&&$('rb0').closest('label'));botao($('xlgcs'));
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&link&&$('xobd').open){clearTimeout(tm);ciclo(gen)}});
$('xobd').addEventListener('close',()=>{clearTimeout(tm);ecra(false)});
$('xobk').addEventListener('change',e=>{D.car=e.target.value;last=null;save();vista();celulas()});
$('xobz').addEventListener('change',e=>{D.alvo=Math.max(20,Math.min(100,parseInt(e.target.value)||80));avisado={};$('xoba').hidden=true;save();vista()});
$('xobw').addEventListener('change',e=>{D.comp=e.target.checked;save()});
$('xobed').addEventListener('toggle',()=>{if($('xobed').open)celulas()});
$('xobgd').addEventListener('toggle',()=>{if($('xobgd').open)graf()});
vista();
});/*/xobd*/</script><!--/xobd-->"""


def aplicar_obd_ui(html):
    """Botao 'Ler do Kia': le a bateria pelo dongle OBD Bluetooth (Chrome no Android). Bloco marcado: retira e volta a pôr."""
    import re
    s = re.sub(r"<!--xobd-->.*?<!--/xobd-->\n?", "", html, flags=re.S)
    i = s.rfind("</body>")
    if i < 0:
        i = len(s)
    return s[:i] + X_OBD + "\n" + s[i:]


def _ntfy(titulo, linhas, prioridade=3, tags=("electric_plug",), clique=None, seq=None):
    """Envia uma mensagem para a app ntfy (variavel NTFY_TOPIC). Devolve False se nao houver topico."""
    topico = os.environ.get("NTFY_TOPIC", "").strip()
    if not topico:
        print("Aviso: NTFY_TOPIC nao definido, nada enviado.")
        return False
    corpo = {"topic": topico, "title": titulo, "message": ("\n".join(linhas) or "Ver no site.") + "\n— Poupar como um Xixaro",
             "tags": list(tags), "priority": prioridade, "click": clique or SITE_URL}
    if seq:
        corpo["sequence_id"] = seq  # a app ntfy substitui a notificacao anterior com o mesmo id
    email = os.environ.get("NTFY_EMAIL", "").strip()
    if email:
        corpo["email"] = email
    servidor = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(servidor + "/", data=json.dumps(corpo).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        print(f"Aviso enviado ({resp.status}): {titulo}")
    return True


def _dados_site():
    """Dados guardados no site (funcao /dados) com o codigo pessoal do segredo SYNC_CODE. {} se nao houver."""
    cod = os.environ.get("SYNC_CODE", "").strip()
    if not cod:
        return {}
    try:
        cab = {"X-Codigo": cod, "User-Agent": "electro-atualizacao/1"}
        if os.environ.get("CF_ACCESS_CLIENT_ID"):  # site trancado com o Cloudflare Access: entra com a chave de servico
            cab["CF-Access-Client-Id"] = os.environ["CF_ACCESS_CLIENT_ID"].strip()
            cab["CF-Access-Client-Secret"] = os.environ.get("CF_ACCESS_CLIENT_SECRET", "").strip()
        req = urllib.request.Request(SITE_URL + "dados", headers=cab)
        j = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8") or "{}")
    except Exception as e:
        print(f"  aviso: nao consegui ler os dados do site ({e})")
        return {}
    return (j or {}).get("dados") or {}


def _alertas_site():
    """Favoritos e limites guardados no site (funcao /dados), com o codigo pessoal no segredo SYNC_CODE."""
    d = _dados_site()
    if not d:
        return {}
    al, out = d.get("al") or {}, {}
    for k in d.get("fav") or []:
        p = str(k).split("|")
        if len(p) < 3:
            continue
        a = al.get(k) or {}
        lim = a.get("l")
        out[(p[0], p[1], "|".join(p[2:]))] = {"limite": float(lim) if isinstance(lim, (int, float)) else None,
                                              "avariado": a.get("o") is not False, "livre": bool(a.get("lv"))}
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


def _subidas_fichas(cv, cn):
    """Fichas (tipo + kW) com preco por kWh, ativacao ou preco por minuto mais alto do que antes."""
    if not isinstance(cv, list) or not isinstance(cn, list):
        return []
    e = lambda v, d=2: f"{v:.{d}f}".replace(".", ",") + " €"
    velho = {}
    for c in cv:
        if isinstance(c, list) and len(c) >= 5:
            velho.setdefault((c[0], c[1]), c)
    out, vistos = [], set()
    for c in cn:
        if not isinstance(c, list) or len(c) < 5 or (c[0], c[1]) in vistos or (c[0], c[1]) not in velho:
            continue
        vistos.add((c[0], c[1]))
        o, p = velho[(c[0], c[1])], []
        for k, nome, d in ((2, "kWh", 2), (3, "ativação", 2), (4, "minuto", 3)):
            a, b = o[k], c[k]
            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b - a >= 0.005:
                p.append(f"{nome} {e(a, d)} → {e(b, d)}")
        if p:
            out.append(f"{c[0]}{' ' + str(c[1]) + ' kW' if c[1] else ''}: " + ", ".join(p))
    return out


def avisar_favoritos(L_hoje, site=None):
    """Avisos dos favoritos depois da recolha de precos de hoje.
    1) Aviso proprio sempre que um favorito sobe de preco (preco mais baixo ou qualquer ficha: kWh, ativacao, minuto).
    2) Outro aviso para descidas e para o limite escolhido."""
    al = ler_alertas()
    if not al:
        return
    fich = {}
    if site:  # comparar diretamente com a versao do site antes da recolha de hoje (apanha todos os precos)
        bak = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(site))), f"site_antes_{time.strftime('%Y-%m-%d')}.html")
        if os.path.exists(bak) and os.path.exists(site):
            try:
                velho = {(x[0], x[1], x[2]): x for x in _pts(bak)}
                fmt = lambda v: "" if v is None else f"{v:.2f}".replace(".", ",")
                L_hoje = []
                for x in _pts(site):
                    k = (x[0], x[1], x[2])
                    if k in al and k in velho:
                        L_hoje.append(["", "preco", x[0], x[1], x[2], x[4], x[3], fmt(velho[k][7]), fmt(x[7]), ""])
                        sf = _subidas_fichas(velho[k][17] if len(velho[k]) > 17 else None, x[17] if len(x) > 17 else None)
                        if sf:
                            fich[k] = sf
            except Exception as e:
                print(f"  aviso: nao consegui comparar com {bak} ({e}); uso o historico.")
        else:
            print(f"  aviso: sem {bak}; comparo so o preco mais baixo pelo historico.")
    f = lambda v: float(v.replace(",", ".")) if v else None
    e = lambda v: "sem preço" if v is None else f"{v:.2f}".replace(".", ",") + " €"
    sub, linhas, urg = [], [], False
    for r in L_hoje:
        k = (r[2], r[3], r[4])
        a = al.get(k)
        if not a:
            continue
        antes, dep = f(r[7]), f(r[8])
        lim, nome = a["limite"], f"{r[2][:32]} ({r[6]})"
        subiu = antes is not None and (dep is None or dep - antes >= 0.005)
        if subiu or k in fich:
            t = f"⬆️ {nome}: "
            if subiu:
                t += f"{e(antes)} → {e(dep)}/kWh" + (f" (+{round((dep / antes - 1) * 100)} %)" if dep is not None and antes > 0 else "")
                if lim is not None and antes < lim and (dep is None or dep >= lim):
                    t += f", já não está abaixo do teu limite de {e(lim)}"
            sub.append(t + ("" if not k in fich else ("\n   " if subiu else "") + "; ".join(fich[k])))
        elif lim is not None and dep is not None and dep < lim and (antes is None or antes >= lim):
            linhas.append(f"✅ {nome}: {e(antes)} → {e(dep)}, abaixo do teu limite de {e(lim)}"); urg = True
        elif antes is not None and dep is not None and antes - dep >= 0.005:
            linhas.append(f"⬇️ {nome}: {e(antes)} → {e(dep)}")
    try:
        lmax = _lmax(_dados_site())
    except Exception:
        lmax = 0.35
    caro = []
    if lmax is not None:
        for r in L_hoje:
            k = (r[2], r[3], r[4])
            if k not in al:
                continue
            antes, dep = f(r[7]), f(r[8])
            if dep is not None and dep > lmax + 1e-9 and (antes is None or antes <= lmax + 1e-9):
                caro.append(f"🔴 {r[2][:32]} ({r[6]}): {e(antes)} → {e(dep)}/kWh")
    if caro:
        _ntfy(f"🔴 Acima de {lmax:.2f} €/kWh: {len(caro)} {'favorito' if len(caro) == 1 else 'favoritos'}".replace(".", ",", 1), caro,
              prioridade=5, tags=("red_circle", "star"))
    if sub:
        _ntfy(f"⬆️ Subiu o preço: {len(sub)} {'favorito' if len(sub) == 1 else 'favoritos'}", sub,
              prioridade=5, tags=("arrow_up", "star"))
    else:
        print("  favoritos: nenhuma subida de preco hoje.")
    if linhas:
        _ntfy(f"⭐ Favoritos: {len(linhas)} {'mudança' if len(linhas) == 1 else 'mudanças'} de preço", linhas,
              prioridade=5 if urg else 4, tags=("star",))

LD_PERDAS = {"ford": [15, 10, 9, 6, 8], "kia": [15, 12, 12, 6, 8], "out": [15, 10, 9, 6, 8]}
CARROS = {"ford": ("Ford Explorer", 77, 18), "kia": ("Kia e-Niro", 64, 17), "out": ("Outro carro", 60, 18)}


def resumo_semanal(site):
    """Domingo: resumo dos ultimos 7 dias por carro (gasto, poupanca fora de casa, comparacao com combustivel)
    e favoritos que mudaram de preco. Le os carregamentos do site (segredo SYNC_CODE)."""
    import csv, datetime
    d = _dados_site()
    hoje = datetime.date.today()
    ini = (hoje - datetime.timedelta(days=6)).isoformat()
    e = lambda v: f"{v:.2f}".replace(".", ",") + " €"
    sg = lambda v: ("+" if v >= 0 else "−") + e(abs(v))
    linhas = []
    if not d:
        linhas.append("Sem carregamentos: falta o segredo SYNC_CODE ou o ☁️ Guardar no site.")
    hp, hk = float(d.get("hp") or 0.15), float(d.get("hk") or 7.4)
    loss = d.get("loss") or {}
    fuel = d.get("fuel") or {"t": "g", "p": 1.70, "l": 6}
    cons = d.get("cons") or {}
    log = [s for s in (d.get("log") or []) if isinstance(s, dict) and s.get("kwh")]

    hpc, hkc = d.get("hpc") or {}, d.get("hkc") or {}
    hpo = lambda ck: float(hpc.get(ck)) if hpc.get(ck) is not None else hp
    hko = lambda ck: float(hkc.get(ck)) if hkc.get(ck) is not None else hk

    def lp(ck, dc, pw):
        l = loss.get(ck) or LD_PERDAS.get(ck) or LD_PERDAS["ford"]
        return (l[3] if pw <= 50 else l[4]) / 100 if dc else (l[0] if pw <= 3.7 else l[1] if pw <= 11 else l[2]) / 100

    def lch(s, ck):
        return lp(ck, False, hko(ck)) if s.get("casa") else lp(ck, True, 100) if s.get("dc") else lp(ck, False, 11)

    def consumo(ck):
        L = sorted([s for s in log if s.get("car") == ck], key=lambda s: s.get("d", ""))
        ix = [i for i, s in enumerate(L) if s.get("km")]
        if len(ix) >= 2:
            km = L[ix[-1]]["km"] - L[ix[0]]["km"]
            if km >= 50:
                v = sum(L[i]["kwh"] / (1 + lch(L[i], ck)) for i in range(ix[0] + 1, ix[-1] + 1)) / km * 100
                if v >= .8 * CARROS[ck][2]:  # abaixo disto faltam carregamentos: nao serve de consumo real
                    return v
        return cons.get(ck) or CARROS[ck][2]

    sem = [s for s in log if ini <= str(s.get("d", ""))[:10] <= hoje.isoformat()]
    fn = "gasolina" if fuel.get("t") != "d" else "gasóleo"
    for ck in sorted({s.get("car") or "?" for s in sem}, key=lambda c: ["kia", "ford", "out"].index(c) if c in CARROS else 9):
        S_ = [s for s in sem if (s.get("car") or "?") == ck]
        k = ck if ck in CARROS else "kia"
        fora = [s for s in S_ if not s.get("casa")]
        casa = [s for s in S_ if s.get("casa")]
        pago = sum(s["c"] for s in S_)
        kwh = sum(s["kwh"] for s in S_)
        em_casa = sum(s["kwh"] / (1 + lch(s, k)) * (1 + lp(k, False, hko(k))) * hpo(k) for s in fora)
        km = sum(s["kwh"] / (1 + lch(s, k)) for s in S_) / consumo(k) * 100
        comb = km * float((fuel.get("lc") or {}).get(k) or fuel.get("l") or 6) / 100 * preco_comb(fuel, hoje.strftime("%Y-%m"))
        nome = CARROS[ck][0] if ck in CARROS else "Sem carro indicado"
        t = f"🚗 {nome}: {len(S_)} {'carregamento' if len(S_) == 1 else 'carregamentos'}, {kwh:.1f} kWh, pagaste {e(pago)}".replace(".", ",", 1)
        if fora:
            t += f"\n   Poupança fora de casa: {sg(em_casa - sum(s['c'] for s in fora))}"
        sol = sum(s["kwh"] for s in S_ if s.get("solar"))
        if sol:
            t += f"\n   ☀️ Solar: {sol:.1f} kWh a 0 €, poupaste {e(sol * hpo(k))}".replace(".", ",", 1)
        t += f"\n   vs {fn} (~{round(km)} km): {sg(comb - pago)}"
        linhas.append(t)
    if d and not sem:
        linhas.append("Nenhum carregamento registado esta semana.")
    # favoritos que mudaram de preco na semana
    fav = {tuple(str(k).split("|", 2)) for k in (d.get("fav") or [])} | set(ler_alertas().keys())
    fich = os.path.join(os.path.dirname(os.path.abspath(site)), "historico.csv")
    mud = []
    if fav and os.path.exists(fich):
        f = lambda v: float(v.replace(",", ".")) if v else None
        with open(fich, encoding="utf-8-sig", newline="") as fh:
            for r in csv.reader(fh, delimiter=";"):
                if len(r) > 8 and r[1] == "preco" and ini <= r[0] <= hoje.isoformat() and (r[2], r[3], r[4]) in fav:
                    a, b = f(r[7]), f(r[8])
                    if a is not None and b is not None and abs(b - a) >= 0.005:
                        mud.append(f"{'⬆️' if b > a else '⬇️'} {r[2][:30]} ({r[6]}): {e(a)} → {e(b)}")
    linhas.append("⭐ Favoritos: " + ("sem mudanças de preço esta semana." if not mud else f"{len(mud)} mudanças"))
    linhas += mud[:15]
    _ntfy(f"📊 Resumo da semana ({(hoje - datetime.timedelta(days=6)).strftime('%d/%m')} a {hoje.strftime('%d/%m')})", linhas,
          prioridade=3, tags=("bar_chart",))


def km_lidos(log, ck, m, hoje):
    """Km do mes pelo conta-quilometros escrito nos carregamentos (None se nao cobrir pelo menos 80 % do mes)."""
    import datetime
    pt = []
    for s in sorted((s for s in log if s.get("car") == ck and isinstance(s.get("km"), (int, float)) and s["km"] > 0), key=lambda s: str(s["d"])):
        try:
            x = datetime.datetime.fromisoformat(str(s["d"])[:16]).timestamp()
        except ValueError:
            continue
        if not pt or (x > pt[-1][0] and s["km"] >= pt[-1][1]):
            pt.append((x, s["km"]))
    if len(pt) < 2:
        return None
    a = datetime.datetime(int(m[:4]), int(m[5:7]), 1)
    f = min((a + datetime.timedelta(days=32)).replace(day=1), datetime.datetime(hoje.year, hoje.month, hoje.day) + datetime.timedelta(days=1))
    a, f = a.timestamp(), f.timestamp()
    x, y = max(a, pt[0][0]), min(f, pt[-1][0])
    if f <= a or (y - x) / (f - a) < .8:
        return None

    def v(z):
        for p, q in zip(pt, pt[1:]):
            if z <= q[0]:
                return p[1] + (q[1] - p[1]) * (z - p[0]) / (q[0] - p[0])
        return pt[-1][1]
    return round(v(y) - v(x)) or None


def resumo_mensal(site, forcar=False):
    """Ultimo dia do mes: gasto e poupanca por carro, o que correu bem e uma dica. Corre nos dias 28-31 e so envia
    se amanha for dia 1 (ou se for pedido a mao, forcar=True)."""
    import datetime
    hoje = datetime.date.today()
    if not forcar and (hoje + datetime.timedelta(days=1)).day != 1:
        print("  resumo do mes: hoje nao e o ultimo dia do mes.")
        return
    d = _dados_site() or {}
    e = lambda v: f"{v:.2f}".replace(".", ",") + " €"
    sg = lambda v: ("+" if v >= 0 else "−") + e(abs(v))
    k1 = lambda v: f"{v:.1f}".replace(".", ",")
    hp, hk = float(d.get("hp") or 0.15), float(d.get("hk") or 7.4)
    hpc, hkc, loss = d.get("hpc") or {}, d.get("hkc") or {}, d.get("loss") or {}
    hpo = lambda ck: float(hpc.get(ck)) if hpc.get(ck) is not None else hp
    hko = lambda ck: float(hkc.get(ck)) if hkc.get(ck) is not None else hk
    fuel, cons, kmm = d.get("fuel") or {"t": "g", "p": 1.70, "l": 6}, d.get("cons") or {}, d.get("kmm") or {}

    def lp(ck, dc, pw):
        l = loss.get(ck) or LD_PERDAS.get(ck) or LD_PERDAS["ford"]
        return (l[3] if pw <= 50 else l[4]) / 100 if dc else (l[0] if pw <= 3.7 else l[1] if pw <= 11 else l[2]) / 100

    lch = lambda s, ck: lp(ck, False, hko(ck)) if s.get("casa") else lp(ck, True, 100) if s.get("dc") else lp(ck, False, 11)
    em_casa = lambda s, ck: s["kwh"] / (1 + lch(s, ck)) * (1 + lp(ck, False, hko(ck))) * hpo(ck)
    log = [s for s in (d.get("log") or []) if isinstance(s, dict) and s.get("kwh") and s.get("c") is not None]
    m = hoje.strftime("%Y-%m")
    ant = (hoje.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")
    mes = [s for s in log if str(s.get("d", ""))[:7] == m]
    MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"]
    titulo = f"🗓️ O teu {MESES[hoje.month - 1]}"
    if not d:
        _ntfy(titulo, ["Sem carregamentos: falta o segredo SYNC_CODE ou o ☁️ Guardar no site."], prioridade=3, tags=("calendar",))
        return
    if not mes:
        _ntfy(titulo, ["Nenhum carregamento registado este mês. Regista-os no site (⚡ Carreguei aqui) para teres o resumo."], prioridade=3, tags=("calendar",))
        return
    fn = "gasolina" if fuel.get("t") != "d" else "gasóleo"
    linhas, tot, tpou, tcomb, fora_caro, kdc, kall = [], 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    for ck in sorted({s.get("car") or "?" for s in mes}, key=lambda c: ["kia", "ford", "out"].index(c) if c in CARROS else 9):
        S_ = [s for s in mes if (s.get("car") or "?") == ck]
        k = ck if ck in CARROS else "kia"
        fora = [s for s in S_ if not s.get("casa")]
        pago, kwh = sum(s["c"] for s in S_), sum(s["kwh"] for s in S_)
        pf = sum(em_casa(s, k) - s["c"] for s in fora)
        bat = sum(s["kwh"] / (1 + lch(s, k)) for s in S_)
        kr = (kmm.get(k) or {}).get(m)
        kr = kr if isinstance(kr, (int, float)) and kr > 0 else km_lidos(log, k, m, hoje)
        km = kr if isinstance(kr, (int, float)) and kr > 0 else bat / float(cons.get(k) or CARROS[k][2]) * 100
        comb = km * float((fuel.get("lc") or {}).get(k) or fuel.get("l") or 6) / 100 * preco_comb(fuel, m)
        tot += pago; tpou += pf; tcomb += comb
        # menos de 80 % da energia que os km pedem: faltam carregamentos; estima o custo com o consumo normal do carro
        falta, pede = 0.0, km * CARROS[k][2] / 100
        if kr and bat < .8 * pede:
            tk = [s for s in log if s.get("car") == k]
            bk = sum(s["kwh"] / (1 + lch(s, k)) for s in tk)
            falta = (pede - bat) * (sum(s["c"] for s in tk) / bk if len(tk) >= 5 and bk > 50 else hpo(k) * (1 + lp(k, False, hko(k))))
            tcomb -= falta
        fora_caro += sum(max(0, s["c"] - em_casa(s, k)) for s in fora)
        kdc += sum(s["kwh"] for s in fora if s.get("dc")); kall += kwh
        nome = CARROS[ck][0] if ck in CARROS else "Sem carro indicado"
        t = f"🚗 {nome}: {e(pago)} em {len(S_)} {'carregamento' if len(S_) == 1 else 'carregamentos'} ({k1(kwh)} kWh, {'' if kr else '~'}{round(km)} km"
        t += f", {'~' if falta else ''}{e((pago + falta) / km * 100)}/100 km)" if km > 0 else ")"
        if fora:
            t += f"\n   Poupança fora de casa: {sg(pf)}"
        sol = sum(s["kwh"] for s in S_ if s.get("solar"))
        if sol:
            t += f"\n   ☀️ Solar: {k1(sol)} kWh a 0 €, poupaste {e(sol * hpo(k))}"
        t += f"\n   vs {fn}: {sg(comb - pago - falta)}" + (f" (estimado: faltam carregamentos, ~{e(falta)})" if falta else "")
        linhas.append(t)
    pa = sum(s["c"] for s in log if str(s.get("d", ""))[:7] == ant)
    t = f"💶 Total do mês: {e(tot)} · vs {fn}: {sg(tcomb - tot)}"
    if pa:
        t += f" · mês anterior {e(pa)} ({'+' if tot >= pa else '−'}{round(abs(tot / pa - 1) * 100)} %)"
    linhas.append(t)
    # o que correu bem
    fora = [s for s in mes if not s.get("casa") and s["kwh"] >= 3]
    bom = []
    if fora:
        b = min(fora, key=lambda s: s["c"] / s["kwh"])
        bom.append(f"🏆 Mais barato fora: {str(b.get('n') or 'posto')[:30]} a {e(b['c'] / b['kwh']).replace(' €', ' €/kWh')} ({str(b['d'])[8:10]}/{str(b['d'])[5:7]})")
        g = max(fora, key=lambda s: em_casa(s, s.get("car") if s.get("car") in CARROS else "kia") - s["c"])
        gv = em_casa(g, g.get("car") if g.get("car") in CARROS else "kia") - g["c"]
        if gv > 0.5:
            bom.append(f"👍 Melhor carregamento: {str(g.get('n') or 'posto')[:30]}, poupaste {e(gv)} face a casa")
    sol = sum(s["kwh"] for s in mes if s.get("solar"))
    if sol:
        bom.append(f"☀️ {k1(sol)} kWh do sol, de graça")
    if bom:
        linhas.append("✅ Correu bem:\n   " + "\n   ".join(bom))
    # uma dica simples
    if fora_caro >= 2:
        dica = f"Pagaste {e(fora_caro)} a mais em postos mais caros do que casa. Quando der, carrega em casa ou usa ⚡ \"Onde carregar hoje\"."
    elif kall and kdc / kall > 0.4:
        dica = f"{round(kdc / kall * 100)} % da energia foi em DC rápido. Em viagem, para aos 80 %: acima disso o carregamento fica lento e caro."
    elif not any((kmm.get(ck) or {}).get(m) for ck in ("kia", "ford")):
        dica = "Escreve os km de cada carro neste mês (📒 Carregamentos): o consumo e o custo por km ficam certos."
    else:
        dica = "Bom mês! Confirma os favoritos e o limite de preço em Mais › Avisos para não perderes descidas."
    linhas.append("💡 " + dica)
    _ntfy(titulo, linhas, prioridade=3, tags=("calendar", "bar_chart"))


def avisar_perto(L, site):
    """Postos novos ou que baixaram hoje para menos do limite, perto do local guardado no site (S.nb)."""
    import math
    nb = (_dados_site() or {}).get("nb") or {}
    if not nb.get("on") or nb.get("lat") is None or not site or not os.path.exists(site):
        return
    lim, raio = float(nb.get("l") or 0.15), float(nb.get("r") or 20)
    pos = {(x[0], x[1], x[2]): x for x in _pts(site)}
    f = lambda v: float(v.replace(",", ".")) if v else None
    def hav(a, b, c, d):
        t = math.pi / 180
        x, y = math.sin((c - a) * t / 2), math.sin((d - b) * t / 2)
        return 12742 * math.asin(math.sqrt(x * x + math.cos(a * t) * math.cos(c * t) * y * y))
    linhas, vistos = [], set()
    for r in L:
        if len(r) < 9 or r[1] not in ("novo", "preco"):
            continue
        k = (r[2], r[3], r[4]); antes, dep = f(r[7]), f(r[8])
        if k in vistos or k not in pos or dep is None or dep >= lim or (antes is not None and antes <= dep):
            continue
        x = pos[k]; d = hav(nb["lat"], nb["lon"], x[12], x[13])
        if d <= raio:
            vistos.add(k)
            e = lambda v: f"{v:.2f}".replace(".", ",") + " €"
            linhas.append(f"💚 {r[2][:32]} ({r[6]}), a {d:.0f} km: " + (f"{e(antes)} → {e(dep)}" if antes is not None else f"novo, {e(dep)}") + "/kWh")
    if linhas:
        _ntfy(f"💚 Preço baixo perto de ti: {len(linhas)} {'posto' if len(linhas) == 1 else 'postos'}", linhas, prioridade=4, tags=("green_heart",))
    else:
        print("  perto: nenhum posto novo abaixo do limite perto do local guardado.")


CARRO_PY = {"kia": {"n": "Kia e-Niro", "kwh": 64, "ac": 7.2, "dc": 77, "pl": ("T2", "CCS")},
            "ford": {"n": "Ford Explorer", "kwh": 77, "ac": 11, "dc": 135, "pl": ("T2", "CCS")},
            "out": {"n": "Outro carro", "kwh": 60, "ac": 11, "dc": 100, "pl": None}}


def avisar_barato(site):
    """Todos os dias: o posto mais barato perto do local guardado no site (S.nb), com o custo para o carro.
    Usa sempre o mesmo sequence_id, por isso a notificacao de ontem e substituida pela de hoje."""
    import math
    d = _dados_site() or {}
    nb, dia = d.get("nb") or {}, d.get("dia") or {}
    if not dia.get("on") or nb.get("lat") is None or not site or not os.path.exists(site):
        return
    raio = float(dia.get("r") or 15)
    ck = d.get("car") if d.get("car") in CARRO_PY else "kia"
    V = CARRO_PY[ck]
    sa, sb = float(d.get("sa") or 20), float(d.get("sb") or 80)
    sb = max(sa + 1, min(100, sb))
    loss = (d.get("loss") or {}).get(ck) or [15, 12, 12, 6, 8]
    def hav(a, b, c, e):
        t = math.pi / 180
        x, y = math.sin((c - a) * t / 2), math.sin((e - b) * t / 2)
        return 12742 * math.asin(math.sqrt(x * x + math.cos(a * t) * math.cos(c * t) * y * y))
    e2 = lambda v, n=2: f"{v:.{n}f}".replace(".", ",") + " €"
    res = []
    for x in _pts(site):
        if x[7] is None or not x[14] or (len(x) > 16 and x[16] == "O"):
            continue
        dist = hav(nb["lat"], nb["lon"], x[12], x[13])
        if dist > raio:
            continue
        cs = x[17] if len(x) > 17 and isinstance(x[17], list) and x[17] else [["DC" if (x[5] or 0) > 22 else "AC", x[5] or 0, x[7], x[9] or 0, x[10] or 0, 1]]
        best = None
        for c in cs:
            f, kw, p, fee, mn = c[0], float(c[1] or 0), c[2], float(c[3] or 0), float(c[4] or 0)
            if p is None:
                continue
            dc = f in ("CCS", "CHAdeMO", "DC") or (f not in ("T2", "AC") and kw > 22)
            if V["pl"] and f not in ("AC", "DC") and f not in V["pl"]:
                continue
            pw = max(1.0, min(kw or (50 if dc else 11), V["dc"] * 0.7 if dc else V["ac"]))
            l = (loss[3] if pw <= 50 else loss[4]) / 100 if dc else (loss[1] if pw <= 11 else loss[2]) / 100
            kwh = V["kwh"] * (sb - sa) / 100 * (1 + l)
            h = kwh / pw
            tot = kwh * p + fee + mn * h * 60
            if best is None or tot < best[0]:
                best = (tot, f, kw, p, fee, mn, h)
        if best:
            res.append((best[0], dist, x, best))
    if not res:
        print("  barato: nenhum posto com preco no raio escolhido.")
        return
    res.sort(key=lambda r: (r[0], r[1]))
    linhas = []
    for k, (tot, dist, x, b) in enumerate(res[:3]):
        _, f, kw, p, fee, mn, h = b
        extra = (f" + ativação {e2(fee)}" if fee else "") + (f" + {e2(mn, 3)}/min" if mn else "")
        linhas.append(f"{k + 1}. {x[0][:30]} ({x[3]}, {dist:.0f} km): {f} {kw:g} kW, {e2(p, 3)}/kWh{extra} → ≈ {e2(tot)}, ~{round(h * 60)} min")
    t0 = res[0][2]
    _ntfy(f"💶 Mais barato perto de ti hoje: {e2(res[0][0])} ({V['n']}, {sa:g}→{sb:g} %)", linhas, prioridade=3,
          tags=("moneybag",), clique=f"{SITE_URL}#p={t0[12]:.5f},{t0[13]:.5f}", seq="barato-do-dia")


DATAS_NOME = {"seg": "Seguro", "iuc": "IUC", "ipo": "Inspeção"}


def avisar_datas():
    """Seguro, IUC e inspecao de cada carro (guardados no site): aviso a 30, 7, 1 e 0 dias."""
    import datetime
    d = _dados_site() or {}
    dt = d.get("dt") or {}
    hoje = datetime.date.today()
    linhas = []
    for ck, nome in (("kia", "Kia e-Niro"), ("ford", "Ford Explorer"), ("out", "Outro carro")):
        for k, n in DATAS_NOME.items():
            x = (dt.get(ck) or {}).get(k) or {}
            try:
                dia = datetime.date.fromisoformat(str(x.get("d") or ""))
            except ValueError:
                continue
            while (dia - hoje).days < -30:  # repete-se todos os anos
                dia = dia.replace(year=dia.year + 1) if (dia.month, dia.day) != (2, 29) else datetime.date(dia.year + 1, 2, 28)
            falta = (dia - hoje).days
            if falta in (30, 7, 1, 0):
                custo = x.get("c")
                quando = "hoje" if falta == 0 else "amanhã" if falta == 1 else f"daqui a {falta} dias"
                linhas.append(f"📅 {nome}: {n} {quando} ({dia.strftime('%d/%m/%Y')})" + (f", {custo:.2f} €".replace(".", ",") if isinstance(custo, (int, float)) else ""))
    if linhas:
        _ntfy("📅 Datas dos carros", linhas, prioridade=4, tags=("calendar",))
    else:
        print("  datas: nada a avisar hoje.")


MANUT_N = {"pr": ("Ver a pressão dos pneus", 30), "rev": ("Revisão", 365)}


def _lmax(d):
    x = (d or {}).get("lmax") or {}
    if x.get("on") is False:
        return None
    try:
        return float(x.get("v", 0.35))
    except (TypeError, ValueError):
        return 0.35


def avisar_manut():
    """Pneus e manutencao de cada carro (guardados no site): pressao, rotacao e revisao (por data ou km)."""
    import datetime
    d = _dados_site() or {}
    mt = d.get("mt") or {}
    hoje = datetime.date.today()
    linhas = []
    for ck, nome in (("kia", "Kia e-Niro"), ("ford", "Ford Explorer"), ("out", "Outro carro")):
        m = mt.get(ck) or {}
        odo = m.get("odo") if isinstance(m.get("odo"), (int, float)) else None
        def dia(x):
            try:
                return datetime.date.fromisoformat(str(x or "")[:10])
            except ValueError:
                return None
        pr = m.get("pr") or {}
        d0 = dia(pr.get("d"))
        if d0:
            n = int(pr.get("n") or 30)
            falta = n - (hoje - d0).days
            if falta == 0 or (falta < 0 and -falta % 7 == 0):
                linhas.append(f"🛞 {nome}: ver a pressão dos pneus" + (f" (última há {(hoje - d0).days} dias)"))
        rv = m.get("rev") or {}
        d0 = dia(rv.get("d"))
        if d0:
            try:
                due = d0.replace(year=d0.year + max(1, round((rv.get("nd") or 365) / 365)))
            except ValueError:
                due = d0 + datetime.timedelta(days=int(rv.get("nd") or 365))
            falta = (due - hoje).days
            if falta in (30, 7, 0):
                linhas.append(f"🔧 {nome}: revisão " + ("hoje" if falta == 0 else f"daqui a {falta} dias") + f" ({due.strftime('%d/%m/%Y')})")
        if odo is not None and hoje.weekday() == 0:  # km: lembrete as segundas, quando faltam 1000 km ou menos
            for k, t, dn in (("rev", "revisão", 30000), ("rot", "rodar os pneus", 10000)):
                x = m.get(k) or {}
                if isinstance(x.get("km"), (int, float)):
                    falta = x["km"] + (x.get("nkm") or dn) - odo
                    if falta <= 1000:
                        linhas.append(f"🔧 {nome}: {t} " + (f"daqui a {round(falta)} km" if falta > 0 else f"passou há {round(-falta)} km"))
    if linhas:
        _ntfy("🔧 Manutenção dos carros", linhas, prioridade=4, tags=("wrench",))
    else:
        print("  manutencao: nada a avisar hoje.")


def avisar_estado(P, antes):
    """Favoritos (alertas.csv) que ficaram fora de servico ou voltaram a funcionar desde a leitura anterior."""
    al = ler_alertas()
    if not al or not os.environ.get("NTFY_TOPIC", "").strip():
        return
    linhas = []
    for x, est0 in zip(P, antes):
        a = al.get((x[0], x[1], x[2]))
        if not a:
            continue
        est = x[16] if len(x) > 16 else None
        if a.get("livre") and est0 == "C" and est == "A":
            linhas.append(f"🟢 {x[0][:32]} ({x[3]}): ficou livre")
        if not a["avariado"]:
            continue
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
    "name": "Poupar como um Xixaro", "short_name": "Xixaro", "lang": "pt-PT",
    "start_url": "./", "scope": "./", "display": "standalone", "background_color": "#ffffff", "theme_color": "#1f6feb",
    "description": "Preços, estado e rotas dos carregadores da Electroverse",
    "share_target": {"action": "./recibo-partilhado", "method": "POST", "enctype": "multipart/form-data",
                     "params": {"files": [{"name": "recibo", "accept": ["application/pdf", ".pdf"]}]}},
    "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
              {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
}
PWA_SW = """// Guarda a pagina para abrir sem rede (os favoritos e os precos da ultima versao). Gerado por atualizar_pt_es.py
const C='ev-v2';
self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.addAll(['./','manifest.webmanifest','icon-192.png','icon-512.png','ocupacao.json','historico.csv','novos.json','precos.json']).catch(()=>{})))});
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{const u=new URL(e.request.url);
  // recibos partilhados com a app: ficam neste aparelho ate a pagina os ler
  if(e.request.method==='POST'&&u.origin===location.origin&&u.pathname.endsWith('/recibo-partilhado')){
    e.respondWith((async()=>{try{const fs=(await e.request.formData()).getAll('recibo').filter(f=>f&&f.size),c=await caches.open('ev-recibos'),t=Date.now();
      await Promise.all(fs.map((f,i)=>c.put('./recibo-'+t+'-'+i,new Response(f))))}catch(x){}
      return Response.redirect('./#recibo',303)})());return}
  if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname.startsWith('/estado')||u.pathname.startsWith('/dados')||u.pathname.startsWith('/atualizar'))return;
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
        with open(os.path.join(pasta, "versao.txt"), "w", encoding="utf-8") as f:
            f.write(versao_site())
        for n in (192, 512):
            p = os.path.join(pasta, f"icon-{n}.png")
            if not os.path.exists(p):
                with open(p, "wb") as f:
                    f.write(_png(n))
    except OSError as e:
        print(f"  aviso: ficheiros da app nao escritos ({e})")


def avisar_rapido(pasta):
    """No fim de uma atualizacao rapida (botao do site): diz no telemovel que precos mudaram, que nada mudou ou que falhou."""
    if os.environ.get("RESULTADO", "success") != "success":
        _ntfy("⚠️ A atualização de preços falhou", ["Os preços no site não mudaram. Tenta outra vez daqui a uns minutos."], prioridade=3, tags=())
        return
    with open(_fich_rapido(pasta), encoding="utf-8") as f:
        d = json.load(f)
    M, n = d["mudancas"], d["lidos"]
    if not M:
        _ntfy("✅ Preços atualizados: nada mudou", [f"{n} postos relidos (favoritos e até 0,20 €)."], prioridade=3, tags=())
        return
    M.sort(key=lambda m: ({"baixou": 0, "subiu": 1}.get(m["t"], 2), m["p"]))
    ic = {"baixou": "⬇️", "subiu": "⬆️"}
    linhas = [f"{ic.get(m['t'], '🔁')} {m['txt']}" for m in M[:10]]
    if len(M) > 10:
        linhas.append(f"+ {len(M) - 10} outras mudanças.")
    linhas.append(f"{n} postos relidos.")
    _ntfy(f"⚡ Preços atualizados: {len(M)} {'mudou' if len(M) == 1 else 'mudaram'}", linhas, prioridade=3, tags=())


def avisar(site):
    """Envia para o telemovel (ntfy) um resumo das mudancas de preco de hoje. Precisa da variavel NTFY_TOPIC."""
    import csv
    topico = os.environ.get("NTFY_TOPIC", "").strip()
    if not topico:
        print("Aviso: NTFY_TOPIC nao definido, nada enviado.")
        return
    if os.environ.get("RESULTADO", "success") != "success":
        _ntfy("⚠️ A atualização diária dos preços falhou", ["O site continua com os preços da última recolha completa."], prioridade=3, tags=())
        return
    if os.environ.get("COMPLETA", "1") != "1":
        _ntfy("⚠️ A atualização diária ficou a meio", ["O site continua com os preços anteriores. A próxima recolha continua de onde esta parou."], prioridade=3, tags=())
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
        avisar_barato(site)
    except Exception as e:
        print(f"Aviso do mais barato do dia nao enviado: {e}")
    try:
        avisar_manut()
    except Exception as e:
        print(f"Aviso da manutencao nao enviado: {e}")
    try:
        avisar_datas()
    except Exception as e:
        print(f"Aviso das datas nao enviado: {e}")
    try:
        avisar_perto(L, site)
    except Exception as e:
        print(f"Aviso de preco baixo perto nao enviado: {e}")
    try:
        avisar_favoritos(L, site)
    except Exception as e:
        print(f"Aviso dos favoritos nao enviado: {e}")
    if not L:
        _ntfy("✅ Atualização diária concluída: nenhum preço mudou", ["Todos os postos foram relidos."], prioridade=3, tags=())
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
    titulo = f"✅ Preços atualizados {dd}: {len(bar)} mais baratos, {len(car)} mais caros, {len(nov)} novos"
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
    ap.add_argument("--rapido", action="store_true",
                    help="rele so os favoritos e os postos abaixo do limite, a partir da ultima recolha guardada em --out")
    ap.add_argument("--publicar", action="store_true", help="no fim publica no Cloudflare Pages (wrangler)")
    ap.add_argument("--semanal", action="store_true",
                    help="so envia para o telemovel o resumo da semana (carregamentos por carro e favoritos)")
    ap.add_argument("--mensal", action="store_true",
                    help="resumo do mes no telemovel (so no ultimo dia do mes, salvo --forcar)")
    ap.add_argument("--forcar", action="store_true", help="com --mensal: envia mesmo que nao seja o ultimo dia")
    ap.add_argument("--avisar", action="store_true",
                    help="so envia para o telemovel (ntfy, variavel NTFY_TOPIC) o resumo das mudancas de hoje do historico.csv")
    ap.add_argument("--avisar-rapido", action="store_true",
                    help="so envia para o telemovel o resultado da ultima atualizacao rapida (--rapido)")
    a = ap.parse_args()
    if a.avisar_rapido:
        avisar_rapido(a.out)
        return
    if a.semanal:
        resumo_semanal(a.site)
        return
    if a.mensal:
        resumo_mensal(a.site, a.forcar)
        return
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
        html = garantir_estado_ui(html, agora_pt())
        open(a.site, "w", encoding="utf-8").write(html)
        escrever_pwa(a.site)
        print(f"Site atualizado: {a.site}")
        try:
            atualizar_ocupacao(P, a.site)
        except Exception as e:
            print(f"  aviso: ocupacao nao atualizada ({e})")
        avisar_estado(P, antes)
        rows = None
    elif a.rapido:
        rows = recolher_rapido(paises, a.workers, a.max, a.out, a.site)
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


def chave_preco(x):
    """Chave de um posto no precos.json. Tem de dar o mesmo que kpre() na pagina."""
    return f"{x[12]:.5f}|{x[13]:.5f}|{x[0][:25]}"


def gravar_precos(antigos, P, pasta, dia):
    """Atualiza o precos.json, o historico para os graficos: guarda as mudancas do preco mais baixo de TODOS os postos.
    O historico.csv continua so com os postos baratos, porque e dele que saem a lista Mudancas e os avisos no telemovel.
    d0: primeiro dia; h: posto -> [[dia, antes, depois], ...] (antes = null na primeira vez que o posto aparece);
    f: ultimo preco dos postos que faltam na recolha de hoje (muitos voltam no dia seguinte)."""
    from collections import Counter
    fich = os.path.join(pasta, "precos.json")
    d = {"d0": dia, "h": {}, "f": {}}
    if os.path.exists(fich):
        with open(fich, encoding="utf-8") as f:
            d = json.load(f)
    h = d["h"]

    def precos(L):  # sem os postos repetidos (mesmo sitio e mesmo nome), que nao se distinguem de uma recolha para a outra
        c = Counter(chave_preco(x) for x in L)
        return {k: x[7] for x in L for k in (chave_preco(x),) if c[k] == 1 and x[7] is not None}

    agora = precos(P)
    antes = {**d["f"], **precos(antigos)}
    sitio = lambda k: "|".join(k.split("|")[:2])
    sairam, entraram = {}, Counter(sitio(k) for k in agora if k not in antes)
    for k in antes:
        if k not in agora:
            sairam.setdefault(sitio(k), []).append(k)
    n = 0
    for k, p in agora.items():
        if k not in antes:
            velhas = sairam.get(sitio(k), [])
            if len(velhas) == 1 and entraram[sitio(k)] == 1:  # o mesmo posto com outro nome: fica com o historico
                antes[k] = antes.pop(velhas[0])
                if velhas[0] in h:
                    h[k] = h.pop(velhas[0])
        a = antes.get(k)
        if a is not None and abs(a - p) < 0.005:
            continue
        L = h.setdefault(k, [])
        if L and L[-1][0] == dia:  # segunda mudanca no mesmo dia: fica so a diferenca do dia
            L[-1][2] = p
            if L[-1][1] is not None and abs(L[-1][1] - p) < 0.005:
                L.pop()
        else:
            L.append([dia, a, p])
        if not L:
            del h[k]
        n += 1
    d["f"] = {k: p for k, p in antes.items() if k not in agora}
    with open(fich, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    print(f"  precos.json: {n} mudancas de preco em {dia}, {len(h)} postos com historico")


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
    if a.rapido:  # a data geral continua a ser a da recolha completa; cada posto mostra a sua
        m = re.search(r"preços recolhidos a (\d\d/\d\d/\d{4})", html)
        hoje = m.group(1) if m else hoje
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
    try:
        gravar_precos(antigos, P, os.path.dirname(os.path.abspath(a.site)), dia_iso)
    except Exception as e:
        print(f"  aviso: precos.json nao atualizado ({e})")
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
