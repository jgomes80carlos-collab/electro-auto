#!/usr/bin/env python3
"""Postos da MOBI.E: a lista oficial da rede (data.mobie.pt, lida pela MOBI.E uma vez por dia, de madrugada).

outros_cartoes.py usa-a para por no mapa os postos que a Electroverse nao mostra. Os que estao nas duas fontes
aparecem uma so vez, com o nome da Electroverse, para nao perder favoritos, historico e registos. Os que so a
Electroverse tem ficam como estao.

Resumo das 08:00 no telemovel com os postos novos: python postos_mobie.py --avisar (workflow novos.yml).
mobie_vistos.json guarda os postos ja conhecidos.
"""
import argparse, datetime, io, json, math, os, re, statistics, sys, time, urllib.request
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

AQUI = os.path.dirname(os.path.abspath(__file__))
FICHA = {"Mennekes": "T2", "CCS": "CCS", "CHAdeMO": "CHAdeMO"}
# estado das tomadas: ficheiro DATEX II da MOBI.E para o Ponto de Acesso Nacional (acesso livre, sai de 5 em 5 minutos, ~38 MB)
ESTADO = "https://pgm.mobie.pt/integration/nap/evActualStatus"
ESTADO_JSON = "https://raw.githubusercontent.com/jgomes80carlos-collab/electro-auto/estado-mobie/estado.json"
EST_NAP = {"available": "AVAILABLE", "charging": "CHARGING", "blocked": "CHARGING", "reserved": "CHARGING",
           "outOfOrder": "OUTOFORDER", "inoperative": "OUTOFORDER", "faulted": "OUTOFORDER"}


def metros(a, b, c, d):
    return math.hypot((a - c) * 111200, (b - d) * 111200 * math.cos(math.radians(a)))


def norma(t):
    return re.sub(r"\s+", " ", str(t or "")).strip().lower()


class Grelha:
    """Procura rapida do que esta perto; pos(x) devolve (lat, lon)."""
    def __init__(self, L, pos):
        self.pos, self.g = pos, defaultdict(list)
        for x in L:
            self.g[self._k(*pos(x))].append(x)

    @staticmethod
    def _k(la, lo):
        return math.floor(la * 200), math.floor(lo * 200)   # quadrados de ~550 m por ~420 m

    def perto(self, la, lo, raio):
        a, b = self._k(la, lo)
        L = [(metros(la, lo, *self.pos(x)), x) for i in (-1, 0, 1) for j in (-1, 0, 1) for x in self.g.get((a + i, b + j), ())]
        return sorted((t for t in L if t[0] <= raio), key=lambda t: t[0])


def validos(S):
    return [s for s in S if s.get("lat") is not None and s.get("lng") is not None]


def tomadas(s):
    return [k for k in s.get("sockets") or [] if k.get("connector") in FICHA and k.get("kw")]


def ligar(P, S):
    """Liga os postos do site (P) aos da MOBI.E (S), pelo nome, codigo ou operador e distancia.
    Devolve: postos da MOBI.E que faltam no site; {indice em P: posto da MOBI.E com o mesmo nome};
    {operador na MOBI.E: nome na Electroverse}; indices de P que a MOBI.E nao tem."""
    S = validos(S)
    nomes = defaultdict(list)
    for s in S:
        for k in {norma(s.get("name")), norma(s["code"])} - {""}:
            nomes[k].append(s)
    mesmo, par, inv = {}, defaultdict(Counter), defaultdict(Counter)
    for i, p in enumerate(P):
        L = sorted(((metros(p[12], p[13], s["lat"], s["lng"]), s["code"], s) for s in nomes.get(norma(p[0]), ())), key=lambda t: t[:2])
        if L:
            mesmo[i] = L[0][2]
            if L[0][0] < 300:
                par[p[4]][L[0][2]["partyId"]] += 1
                inv[L[0][2]["partyId"]][p[4]] += 1
    certo = {o: {k for k, n in c.items() if n >= 3 and n >= .02 * sum(c.values()) or n >= .3 * sum(c.values())} for o, c in par.items()}
    # o mesmo nome longe e com outro operador e outro posto
    mesmo = {i: s for i, s in mesmo.items() if metros(P[i][12], P[i][13], s["lat"], s["lng"]) < 300 or s["partyId"] in certo.get(P[i][4], ())}
    do_op = lambda p, s: s["partyId"] in certo.get(p[4], ()) or norma(p[4]) == norma(s["operator"])

    # a Electroverse junta num so posto varios da MOBI.E: as tomadas a mais de cada um dizem quais la estao
    sobra = {i: sum(c[5] for c in p[17] or [] if c[0] in FICHA.values()) for i, p in enumerate(P)}
    usados = set()
    for i, s in mesmo.items():
        if s["code"] not in usados:
            sobra[i] -= len(tomadas(s))
        usados.add(s["code"])
    g, faltam, com_par = Grelha(range(len(P)), lambda i: P[i][12:14]), [], set(mesmo)
    pend = []
    for s in S:
        if s["code"] in usados:
            continue
        # um posto do site sem par pelo nome pode estar um pouco ao lado; um que ja tem par, so mesmo ali
        pend.append((s, [(d, i) for d, i in g.perto(s["lat"], s["lng"], 250) if (d <= 75 or i not in mesmo) and do_op(P[i], s)]))
    pend.sort(key=lambda t: t[1][0][0] if t[1] else 1e9)
    for s, L in pend:
        n = len(tomadas(s))
        i = next((i for _, i in L if sobra[i] >= max(n, 1)), None)
        if i is None:
            faltam.append(s)
        else:
            sobra[i] -= n
            com_par.add(i)
        com_par.update(i for d, i in L if d <= 75)
    return faltam, mesmo, {k: c.most_common(1)[0][0] for k, c in inv.items()}, [i for i in range(len(P)) if i not in com_par]


def juntar(L, raio=60):
    """Junta os postos do mesmo operador que estao no mesmo sitio."""
    grupos = []
    for s in L:
        k = next((k for k in grupos if k[0]["partyId"] == s["partyId"] and metros(k[0]["lat"], k[0]["lng"], s["lat"], s["lng"]) < raio), None)
        if k: k.append(s)
        else: grupos.append([s])
    return grupos


def nome_posto(k, op):
    s = k[0]
    if op in ("Continente", "Tesla"):   # na MOBI.E o nome destes e so um codigo
        return f"{op} {s.get('municipality') or s.get('address') or ''} ({s['code']})"
    return s.get("name") or s["code"]


def fichas(k):
    return sorted(Counter((FICHA[t["connector"]], t["kw"]) for s in k for t in tomadas(s)).items(), key=lambda x: (-x[0][1], x[0][0]))


def novos_postos(faltam, nomes_op, P=()):
    """Os postos da MOBI.E que faltam no site, um por local e operador, no formato da pagina, e as tomadas de cada um
    ({"lat,lon": [[ficha, kW, tomada], ...]}), para lhes ler o estado."""
    out, evses, pinos = [], {}, Grelha([p[12:14] for p in P], lambda x: x)
    for k in juntar(faltam):
        f, s = fichas(k), k[0]
        if not f:
            continue
        op = nomes_op.get(s["partyId"], s["operator"])
        la, lo = s["lat"], s["lng"]
        while pinos.perto(la, lo, 8):   # ja ha um posto neste ponto: 12 m ao lado, para se poder tocar nos dois
            lo = round(lo + 12 / (111200 * math.cos(math.radians(la))), 6)
        pinos.g[pinos._k(la, lo)].append((la, lo))
        out.append([nome_posto(k, op), s.get("address") or "", "", s.get("municipality") or "", op, max(w for (_, w), _ in f), "",
                    None, None, 0, 0, "s", la, lo, 0, None, "U", [[t, w, None, 0, 0, n] for (t, w), n in f], None, f"{la},{lo},m"])
        evses[f"{la:.5f},{lo:.5f}"] = [[FICHA[t["connector"]], t["kw"], t.get("evse") or ""] for x in k for t in tomadas(x)]
    return out, evses


def ler_estado(fich, outros):
    """Le o ficheiro da MOBI.E (fich, aberto em modo binario) e devolve o estado das tomadas dos postos que so ela tem,
    com a forma da resposta de /estado."""
    import xml.etree.ElementTree as ET
    J = json.load(open(outros, encoding="utf-8"))["evses"]
    est, hora, nome = {}, None, lambda e: e.tag.rsplit("}", 1)[-1]
    for _, e in ET.iterparse(fich):
        n = nome(e)
        if n == "publicationTime":
            hora = e.text
        elif n == "refillPointStatus":
            c = {nome(x): x for x in e}
            if "reference" in c and "status" in c:
                est[c["reference"].get("id")] = c["status"].text
        elif n == "energyInfrastructureSiteStatus":
            e.clear()
    if not hora or len(est) < 5000:
        raise RuntimeError(f"ficheiro de estado estranho: {len(est)} tomadas")
    postos = {}
    for k, L in J.items():
        if not any(ev in est for *_, ev in L):
            continue
        F = [{"f": f, "kw": kw, "st": EST_NAP.get(est.get(ev), "UNKNOWN")} for f, kw, ev in L]
        postos[k] = {"evses": dict(Counter(x["st"] for x in F)), "fichas": F}
    return {"asof": hora, "postos": postos}


def letra(evses):
    """Estado do posto no mapa, como o da Electroverse: livre, a carregar, fora de servico ou sem estado."""
    return "A" if evses.get("AVAILABLE") else "C" if evses.get("CHARGING") else "O" if evses.get("OUTOFORDER") else "U"


def por_estado(novos, J):
    """Poe em cada posto que so a MOBI.E tem o ultimo estado lido (ate 3 horas)."""
    hora = datetime.datetime.fromisoformat(J["asof"].replace("Z", "+00:00"))
    velho = (datetime.datetime.now(datetime.timezone.utc) - hora).total_seconds() > 3 * 3600
    for r in novos:
        p = J["postos"].get(f"{r[12]:.5f},{r[13]:.5f}")
        r[16] = letra(p["evses"]) if p and not velho else "U"
    return sum(r[16] != "U" for r in novos)


def correcoes(P, S, mesmo, longe=30000):
    """Postos que a Electroverse poe noutro ponto do pais: [nome, lat, lon, lat certa, lon certa].
    So quando esta longe do concelho e a MOBI.E o tem la; nas diferencas pequenas a MOBI.E nem sempre e a que acerta."""
    conc = defaultdict(list)
    for s in validos(S):
        conc[s.get("municipality")].append((s["lat"], s["lng"]))
    out = []
    for i, s in mesmo.items():
        p, L = P[i], conc[s.get("municipality")]
        if metros(p[12], p[13], s["lat"], s["lng"]) < longe or len(L) < 5:
            continue
        c = [statistics.median(x) for x in zip(*L)]
        if metros(p[12], p[13], *c) > longe and metros(s["lat"], s["lng"], *c) < longe:
            out.append([p[0], p[12], p[13], s["lat"], s["lng"]])
    return out


def corrigir(P, corr):
    """Copia de P com as coordenadas corrigidas; o indice 19 guarda as da Electroverse, para o estado ao vivo."""
    c = {(n, la, lo): (a, b) for n, la, lo, a, b in corr}
    return [p[:12] + list(c[p[0], p[12], p[13]]) + p[14:] + [f"{p[12]},{p[13]}"] if (p[0], p[12], p[13]) in c else p for p in P]


# ---------- resumo das 08:00 ----------
def chave_e(p):
    return f"E|{p[4]}|{p[12]:.3f}|{p[13]:.3f}"


def conhecidos(P, S, so_e):
    v = {s["code"]: [s["partyId"], round(s["lat"], 5), round(s["lng"], 5), str(s.get("id") or "")] for s in validos(S)}
    v.update({chave_e(P[i]): [P[i][4], round(P[i][12], 5), round(P[i][13], 5), ""] for i in so_e})
    return v


def novidades(P, S, so_e, vistos):
    """(postos novos, postos que ja existiam e ganharam tomadas), cada um como (operador, nome, sitio, fichas, lat, lon)."""
    S, ids = validos(S), {v[3] for v in vistos.values() if v[3]}
    L = [s for s in S if s["code"] not in vistos and str(s.get("id") or "-") not in ids]
    g = Grelha(list(vistos.values()), lambda v: v[1:3])
    novos, mais = [], []
    for k in juntar(L):
        s, f = k[0], fichas(k)
        if not f:
            continue
        ja = any(v[0] == s["partyId"] for _, v in g.perto(s["lat"], s["lng"], 75))
        (mais if ja else novos).append((s["operator"], nome_posto(k, s["operator"]), s.get("municipality") or "", f, s["lat"], s["lng"]))
    for i in so_e:
        p = P[i]
        if chave_e(p) in vistos or any(v[0] == p[4] for _, v in g.perto(p[12], p[13], 250)):
            continue
        # um posto que saiu da MOBI.E mas continua na Electroverse nao e novo
        if any(d < 30 for d, _ in g.perto(p[12], p[13], 30)):
            continue
        novos.append((p[4], p[0], p[3], sorted((((c[0], c[1]), c[5]) for c in p[17] or []), key=lambda x: -(x[0][1] or 0)), p[12], p[13]))
    return novos, mais


def txt_fichas(f):
    num = lambda w: str(w).replace(".", ",").removesuffix(",0")
    return ", ".join(f"{n}× {'Tipo 2' if a == 'T2' else a} {num(w)} kW" for (a, w), n in f[:3])


def linha(x):
    op, nome, sitio, f, *_ = x
    t = txt_fichas(f)
    return f"{op} · {nome}" + (f" ({sitio})" if sitio and norma(sitio) not in norma(nome) else "") + (f": {t}" if t else "")


def mensagem(novos, mais, lim=12):
    pl = lambda n, a, b: f"{n} {a if n == 1 else b}"
    pot = lambda x: -max((w or 0 for (_, w), _ in x[3]), default=0)
    novos, mais = sorted(novos, key=pot), sorted(mais, key=pot)
    tit = f"🆕 {pl(len(novos), 'posto novo', 'postos novos')} nas últimas 24 horas" if novos else "Nenhum posto novo nas últimas 24 horas"
    L = ["🔌 " + linha(x) for x in novos[:lim]]
    if len(novos) > lim:
        L.append(f"+ {len(novos) - lim} outros")
    if mais:
        L.append(f"{pl(len(mais), 'posto que já existia ganhou', 'postos que já existiam ganharam')} tomadas:")
        L += ["➕ " + linha(x) for x in mais[:4]]
        if len(mais) > 4:
            L.append(f"+ {len(mais) - 4} outros")
    return tit, L or ["A lista da MOBI.E e a da Electroverse estão iguais às de ontem."]


def guardar_site(pasta, dia, novos, mais, nota=""):
    """novos.json, ao lado do index.html: os resumos dos ultimos 30 dias, para Mais > Mudancas > Postos novos."""
    fich = os.path.join(pasta, "novos.json")
    D = json.load(open(fich, encoding="utf-8"))["dias"] if os.path.exists(fich) else []
    pot = lambda x: -max((w or 0 for (_, w), _ in x[3]), default=0)
    L = lambda X: [[op, nome, sitio, txt_fichas(f), la, lo] for op, nome, sitio, f, la, lo in sorted(X, key=pot)]
    D = [{"dia": dia, "novos": L(novos), "mais": L(mais), "nota": nota}] + [d for d in D if d["dia"] != dia]
    json.dump({"dias": D[:30]}, open(fich, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))


def enviar(titulo, linhas, quando, clique):
    """ntfy com hora marcada (sem email: a ntfy nao aceita email com hora marcada)."""
    topico = os.environ.get("NTFY_TOPIC", "").strip()
    if not topico:
        print("Aviso: NTFY_TOPIC nao definido, nada enviado.")
        return False
    corpo = {"topic": topico, "title": titulo, "message": "\n".join(linhas) + "\n— Poupar como um Xixaro",
             "tags": ["electric_plug"], "priority": 3, "click": clique}
    if quando > time.time() + 15:
        corpo["delay"] = str(int(quando))
    req = urllib.request.Request(os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/") + "/", data=json.dumps(corpo).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        print(f"Aviso entregue a ntfy ({r.status}): {titulo}")
    return True


def testar():
    """Marca uma mensagem para daqui a 30 s num topico so para este teste e confirma que a ntfy a entrega. Nao avisa ninguem."""
    import uuid
    os.environ["NTFY_TOPIC"] = t = "xixaro-teste-" + uuid.uuid4().hex[:16]
    ler = lambda: [json.loads(l) for l in urllib.request.urlopen(f"https://ntfy.sh/{t}/json?poll=1", timeout=30).read().splitlines()]
    enviar("🆕 Teste", ["🔌 linha de teste"], time.time() + 30, oc_site())
    antes = len(ler())
    time.sleep(50)
    L = ler()
    print(f"Antes da hora: {antes} mensagens; depois: {len(L)}. {L[0]['title'] + ' / ' + L[0]['message'] if L else ''}")
    return int(antes != 0 or len(L) != 1)


def main():
    import outros_cartoes as oc
    ap = argparse.ArgumentParser(description="Resumo diario dos postos novos")
    ap.add_argument("--site", default=os.path.join(AQUI, "cf", "site", "index.html"))
    ap.add_argument("--vistos", default=os.path.join(AQUI, "mobie_vistos.json"))
    ap.add_argument("--avisar", action="store_true", help="marca o resumo para as 08:00 de Portugal e guarda os postos vistos")
    ap.add_argument("--ultima", action="store_true", help="ultima tentativa do dia: avisa mesmo sem dados novos da MOBI.E")
    ap.add_argument("--estado", metavar="FICHEIRO", help="le o estado das tomadas na MOBI.E e grava-o neste ficheiro JSON")
    ap.add_argument("--teste", action="store_true", help="so confirma que a ntfy aceita mensagens com hora marcada")
    a = ap.parse_args()
    if a.estado:
        try:   # a ligacao cai as vezes a meio: baixar() repete
            J = ler_estado(io.BytesIO(oc.baixar(ESTADO, 4)), os.path.join(os.path.dirname(a.site), "outros.json"))
        except Exception as e:   # uma leitura falhada nao faz mal: fica a anterior. So e erro se essa ja tiver mais de 3 horas
            hora = datetime.datetime.fromisoformat(json.loads(oc.baixar(ESTADO_JSON))["asof"].replace("Z", "+00:00"))
            if datetime.datetime.now(datetime.timezone.utc) - hora > datetime.timedelta(hours=3):
                raise
            print(f"::warning::Estado nao lido ({e}); fica o de {hora:%H:%M} UTC.")
            return 0
        json.dump(J, open(a.estado, "w", encoding="utf-8"), separators=(",", ":"))
        print(f"Estado das {J['asof']}: {len(J['postos'])} postos.", dict(Counter(letra(p["evses"]) for p in J["postos"].values())))
        return 0
    if a.teste:
        return testar()
    lx = datetime.datetime.now(ZoneInfo("Europe/Lisbon"))
    hoje, oito = lx.strftime("%Y-%m-%d"), lx.replace(hour=8, minute=0, second=0, microsecond=0).timestamp()
    est = json.load(open(a.vistos, encoding="utf-8")) if os.path.exists(a.vistos) else {}
    if a.avisar and est.get("enviado") == hoje:
        print("O resumo de hoje ja foi enviado.")
        return 0
    try:
        J = json.loads(oc.baixar(oc.MOBIE + "stations.json"))
        S = J["stations"]
        if len(validos(S)) < .8 * sum(not k.startswith("E|") for k in est.get("vistos", {})):
            raise RuntimeError(f"so {len(S)} postos na lista")
        atual = J.get("generatedAt", "")[:10] >= hoje
        if not atual and not a.ultima and a.avisar:
            print(f"A MOBI.E ainda nao publicou a lista de hoje (a ultima e de {J.get('generatedAt')}); fica para a tentativa seguinte.")
            return 0
    except Exception as e:
        print(f"::warning::Lista da MOBI.E nao lida: {e}")
        if a.avisar and a.ultima and enviar("⚠️ Resumo dos postos novos falhou", ["Não consegui ler a lista da MOBI.E. Os postos de hoje entram no resumo de amanhã."], oito, oc_site()):
            est["enviado"] = hoje
            json.dump(est, open(a.vistos, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return 0
    P = oc.ler_pts(open(a.site, encoding="utf-8").read())
    so_e = ligar(P, S)[3]
    agora = conhecidos(P, S, so_e)
    if not est.get("vistos"):   # primeira vez: a lista de hoje e o ponto de partida, nada e novo
        print(f"Ponto de partida: {len(agora)} postos.")
        est = {"vistos": agora}
    else:
        novos, mais = novidades(P, S, so_e, est["vistos"])
        tit, L = mensagem(novos, mais)
        nota = "" if atual else "A MOBI.E ainda não publicou a lista de hoje; os postos dela entram no resumo de amanhã."
        if nota:
            L.append(nota)
        print("\n".join([tit] + L))
        if not a.avisar:
            return 0
        um = novos[0] if len(novos) == 1 else None
        if not enviar(tit, L, oito, oc_site() + (f"#p={um[4]:.5f},{um[5]:.5f}" if um else "#novos")):
            return 0
        guardar_site(os.path.dirname(os.path.abspath(a.site)), hoje, novos, mais, nota)
        est["enviado"] = hoje
        est["vistos"].update(agora)   # os que saem ficam guardados: se voltarem, nao sao novos
    json.dump(est, open(a.vistos, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return 0


def oc_site():
    return "https://electro-estado-carregadores.pages.dev/"


if __name__ == "__main__":
    sys.exit(main())
