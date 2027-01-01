#!/usr/bin/env python3
"""Le todos os dias as paginas oficiais dos CEME e diz o que mudou face a nossa tabela (tarifas_ceme.py).

  - preco oficial diferente: grava-o em tarifas_lidas.json (o site passa a usa-lo) e avisa; se a diferenca for grande
    de mais para confiar na leitura (mais de 30 %), so avisa;
  - CEME novo na lista oficial da DGEG: avisa;
  - Plan2Charge com um cartao novo ou um preco que passou a ser diferente do nosso: avisa. Nunca entra no site.
Cada coisa avisa uma vez. O que ja se viu fica em tarifas_lidas.json.

Uso: python verificar_ceme.py [--avisar]
"""
import argparse, concurrent.futures, datetime, html as H, json, re, ssl, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, urllib.robotparser
import tarifas_ceme as TC

UA = "Mozilla/5.0 (compatible; comparador-pessoal/1.0)"
P2C = "https://energy.plan2charge.app/"
DGEG = ("https://www.dgeg.gov.pt/pt/areas-setoriais/energia/energia-eletrica/mobilidade-eletrica/operacao-e-comercializacao/"
        "regime-transitorio/ceme-registados/")
MESES = "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro".split()


def cadeia(host):
    """Ha sites que nao enviam o certificado intermedio (Enable). Vai busca-lo onde o proprio certificado indica, como fazem
    os browsers; a verificacao continua ligada e tem de acabar numa autoridade conhecida."""
    pem = ssl.get_server_certificate((host, 443), timeout=20)
    txt = subprocess.run(["openssl", "x509", "-noout", "-text"], input=pem, capture_output=True, text=True, check=True).stdout
    with urllib.request.urlopen(re.search(r"CA Issuers - URI:(\S+)", txt).group(1), timeout=20) as r: b = r.read(200000)
    c = ssl.create_default_context()
    c.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    c.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(b) if b[:1] == b"\x30" else b.decode())
    return c


def pedir(url, t=60, limite=20 * 1024 * 1024):
    q = urllib.request.Request(urllib.parse.quote(url, safe=":/?&=%#"), headers={"User-Agent": UA, "Accept-Language": "pt-PT,pt"})
    try:
        with urllib.request.urlopen(q, timeout=t) as r: return r.read(limite)
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError): raise
        with urllib.request.urlopen(q, timeout=t, context=cadeia(urllib.parse.urlsplit(url).hostname)) as r: return r.read(limite)


def ler(url, bruto=False):
    """Texto da pagina ou do PDF (bruto: o HTML). Respeita o robots.txt; se nao der, levanta erro."""
    p = urllib.parse.urlsplit(url)
    r = urllib.robotparser.RobotFileParser()
    try:
        r.parse(pedir(f"{p.scheme}://{p.netloc}/robots.txt", 20).decode("utf-8", "replace").splitlines())
    except Exception:
        r = None   # sem robots.txt
    if r and not r.can_fetch(UA, url):
        raise PermissionError("o robots.txt do site nao deixa ler")
    b = pedir(url)
    if b[:4] == b"%PDF":
        t = subprocess.run(["pdftotext", "-layout", "-", "-"], input=b, capture_output=True, check=True).stdout.decode("utf-8", "replace")
    else:
        t = b.decode("utf-8", "replace")
        if bruto: return t
        t = H.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)\b.*?</\1>", " ", t, flags=re.S | re.I)))
    return re.sub(r"\s+", " ", t)


num = lambda x: float(x.replace(",", "."))
N = r"(\d+[.,]\d+)"


def tabela(n, p, dia):
    """(data, precos) que a tabela tem em vigor nesse dia, sem contar o que se leu."""
    c = next(c for c in TC.CEME if c["n"] == n and c["p"] == p)
    d, f, v = max(x for x in c["precos"] if x[0] <= dia)
    return d, (f, v)


def u(n, p):
    return next(c for c in TC.CEME if c["n"] == n and c["p"] == p)["url"]


simples = lambda g: (g[0], g[0])
# (nome, plano, texto a procurar, grupos -> (fora de vazio, vazio), {plano com desconto: parte que se paga}, (pagina com a ligacao, ligacao))
LER = [
    ("Enable Mobility", "Tarifa Simples", N + r" ?€ ?\*? por kWh Portugal continental", simples, {}, None),
    ("Repsol", "Pessoas Singulares", r"Preço tarifa CEME\*? ?-- ?" + N, simples, {}, None),
    ("GoldEnergy", "Não Clientes Goldenergy Comercialização", r"ENERGIA BASE O nosso tarifário " + N + "€ ou " + N, lambda g: (g[1], g[1]), {}, None),
    ("GoldEnergy", "Clientes Goldenergy Comercialização", r"ENERGIA BASE O nosso tarifário " + N + "€ ou " + N, simples, {}, None),
    ("GALP Electric", "Galp Electric Energia Verde", r"Energia vazio " + N + r".{0,60}?fora de vazio " + N, lambda g: (g[1], g[0]),
     {"Cliente com plano de energia Galp (18% desconto)": .82}, ("https://www.galp.com/pt/pt/particulares/estrada/cartao-galpelectric-info", r"galp-electric-tabela-precos[^\"']*\.pdf")),
    ("eVaz Energy", "Plano Move Base", r"Vazio Fora do Vazio Preço/kWh \+ € ?" + N + " € ?" + N, lambda g: (g[1], g[0]), {}, None),
    ("Factor Energia", "VE Card", r"Bi-horária " + N + " € " + N + " €", lambda g: g, {},
     ("https://factorenergia.pt/servicos/cartao-mobilidade-eletrica/", r"Tabela_precos_VECard[^\"']*\.pdf")),
    ("Via Verde", "Via Verde Electric by ECOCHOICE", r"Tarifa de energia " + N + "€", simples, {}, None),
    ("Moeve (Cepsa)", "GOW", r"horario vazio €/kWh " + N + " " + N + r".{0,60}?fora do vazio " + N + " " + N, lambda g: (g[3], g[1]), {},
     ("https://pt.moeveglobal.com/pt/utilizacao/produtos-servicos/carregamento-eletrico", r"condicoes-comerciais[^\"']*\.pdf")),
    ("Zunder", "Tarifa CEME", r"08:00.21:59 " + N + " " + N + r" 22:00.07:59 " + N + " " + N, lambda g: (max(g[:2]), max(g[2:])), {}, None),
    ("miio", "miio, sem subscrição", N + r" ?€ ?/kWh Tarifa fixa na rede miio", simples, {}, None),
]
# paginas que se leem mas nao mandam no site (ver tarifas_ceme.py): avisa se o valor deixar de ser este
VIGIAR = [("EDP Charge", TC.SITE["edp"], r"Cartão EDP Charge Preço de referência na energia: " + N, .2629)]
UC = "https://feed.continente.pt/plug-charge"
LER_FIXOS = [
    ("Continente", UC, [r"Normal \[Até 22 kW\] . " + N, r"Rápido \[Até 120 kW\] . " + N, r"Ultrarrápido \[Até 350 ?kW\] . " + N, r"benefício de " + N]),
    ("GoldEnergy Tudo Incluído", TC.SITE["gold"], [r"TUDO INCLUÍDO O nosso tarifário " + N + "€ ou", r"TUDO INCLUÍDO O nosso tarifário [\d,]+€ ou " + N]),
    ("Moeve preço único", "https://pt.moeveglobal.com/stfls/cepsa-pt/Ficheros/condicoes-gerais-da-promocao-opc-ceme-moeve-260831.pdf", [r"preço final único de até " + N]),
]
UT = "https://teslaligado.pt/superchargers-portugal.html"


def em_vigor(t, dia):
    """Data de entrada em vigor escrita no documento, se for no futuro; senao, hoje."""
    m = re.search(r"em vigor a partir de (\d{1,2}) de (\w+) de (\d{4})", t, re.I)
    if m and m.group(2).lower() in MESES:
        return max(dia, f"{m.group(3)}-{MESES.index(m.group(2).lower()) + 1:02d}-{int(m.group(1)):02d}")
    return dia


def ler_tesla(t):
    """{estacao: [membro min, max, outros min, max, hora em que o minimo comeca, acaba]}"""
    out, pos = {}, [m for m in re.finditer(r"Supercharger d(?:e|o|a|os|as) ([^()]{3,40}?) (?:\([^)]*\) )?(?:Aberta|Fechada|Encerrada)", t)]
    p2 = r"([\d,]+) €(?: a ([\d,]+) €)?/kWh"
    for m, f in zip(pos, pos[1:] + [None]):
        x = t[m.end():f.start() if f else m.end() + 2500]
        a, o = re.search("Preço Tesla " + p2 + r"(?: · mais (barato|caro) das (\d+)h às (\d+)h| a qualquer hora)?", x), re.search("Outros VE " + p2, x)
        if not a: continue
        h = [0, 24] if not a.group(3) else [int(a.group(4)), int(a.group(5))] if a.group(3) == "barato" else [int(a.group(5)), int(a.group(4))]
        par = lambda g: [num(g.group(1)), num(g.group(2) or g.group(1))] if g else [None, None]
        out[m.group(1).strip()] = par(a) + par(o) + h
    return out


def ler_p2c():
    """{cartao: [fora de vazio, vazio]} (ja com as redes) e, nos de preco unico, {cartao: precos}."""
    out = {}
    for f in ("ceme.php", "missing_ceme.php"):
        x = pedir(P2C + f, 40).decode("utf-8", "replace")
        L = re.findall(r"<Entry>(.*?)</Entry>", x, re.S)
        if not L: raise RuntimeError(f + " sem tarifas")
        for e in L:
            g = {k: H.unescape(v).strip() for k, v in re.findall(r"<(\w+)>([^<]*)</\1>", e)}
            v = [re.match(r"[\d,.]+", g.get(k, "")) for k in ("Cheias", "Vazio")]
            if g.get("Tipo") == "Fixo" and g.get("NiveldeTensao") != "MT" and v[0]:
                f_ = num(v[0].group())
                out[f"{g['CEME']}|{g['Tarifario']}|{g.get('Ciclo', '')}"] = [f_, num(v[1].group()) if v[1] and num(v[1].group()) else f_]
    for c in json.loads(pedir(P2C + "flat_ceme.php", 40)):
        if c.get("country") == "PT" and "electroverse" not in c["ceme"].lower():
            out[f"{c['ceme']}|{c['tarifario']}|único"] = [round(float(p["price"]), 3) for o in c["ocpi"] for p in o["price_components"] if p["type"] == "ENERGY"]
    return out


def eur(v):
    return "/".join(dict.fromkeys(f"{x:.4f}".rstrip("0").replace(".", ",") if x is not None else "?" for x in v))


def verificar(E, dia, ler=ler, ler_p2c=ler_p2c):
    """Atualiza E (o tarifas_lidas.json) e devolve as linhas do aviso."""
    lidas, visto, falhas, sinal = (E.setdefault(k, {}) for k in ("lidas", "visto", "falhas", "sinalizados"))
    avisos = []

    def uma_vez(chave, valor, texto):
        if sinal.get(chave) != valor:
            sinal[chave] = valor; avisos.append(texto)

    def comparar(chave, nome, antes, novo, desde, calado=False):
        """antes: valores de hoje no site. Grava o novo se for credivel."""
        novo = [round(x, 4) if x is not None else None for x in novo]
        if list(antes) == novo:
            sinal.pop(chave, None); return True
        if any(a and b and abs(b / a - 1) > .3 for a, b in zip(antes, novo)) or any(x is not None and not 0 < x < 25 for x in novo if x != 0):
            uma_vez(chave, novo, f"{nome}: a página diz {eur(novo)}, nós temos {eur(antes)}. Diferença grande, não mudei.")
            return False
        lidas[chave] = {"v": novo, "desde": desde}
        if not calado: uma_vez(chave, novo, f"{nome}: {eur(antes)} → {eur(novo)} €/kWh" + (f" a partir de {desde[8:]}/{desde[5:7]}" if desde > dia else "") + ". Já atualizado.")
        return True

    def pagina(url, nome):
        try:
            t = textos[url]
            if isinstance(t, Exception): raise t
            return t
        except Exception as e:
            falhou(url, nome, f"{type(e).__name__} {e}")

    def falhou(url, nome, porque):
        falhas[url] = falhas.get(url, 0) + 1
        print(f"- {nome}: {porque} ({falhas[url]}.ª vez)")
        if falhas[url] == 3: avisos.append(f"{nome}: há 3 dias que não consigo ler o preço. Ver {url}")

    def lido(url):
        falhas.pop(url, None); visto[url] = dia

    def tentar(f, *a):
        try: return f(*a)
        except Exception as e: return e

    # os PDF mudam de nome quando mudam os precos: procura a ligacao atual na pagina do CEME
    def alvo(x):
        n, p, *_, onde = x
        if onde:
            b = tentar(lambda: ler(onde[0], bruto=True))
            m = [] if isinstance(b, Exception) else re.findall(r"[^\"'\s<>]*" + onde[1], b)
            print(f"- ligação {n}: {m[:3] if not isinstance(b, Exception) else b}")
            if m: return urllib.parse.urljoin(onde[0], H.unescape(m[0].replace("\\/", "/")))
        return u(n, p)
    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        alvos = list(ex.map(alvo, LER))
        U = list(dict.fromkeys(alvos + [x[1] for x in LER_FIXOS + VIGIAR] + [UT, DGEG]))
        textos = dict(zip(U, ex.map(lambda x: tentar(ler, x), U)))

    for (n, p, rx, val, desc, _), url in zip(LER, alvos):
        t = pagina(url, n)
        if t is None: continue
        m = re.search(rx, t)
        if not m: falhou(url, f"{n} ({p})", "preço não encontrado na página"); continue
        novo, desde = val([num(g) for g in m.groups()]), em_vigor(t, dia)
        lido(url); lido(u(n, p)); print(f"- {n} | {p}: {eur(novo)}" + (f" desde {desde}" if desde > dia else ""))
        for p2, k in {p: 1, **desc}.items():
            d, base = tabela(n, p2, desde)
            antes = TC.valor(E, n + "|" + p2, base, desde, d)
            if k != 1 and all(abs(a - b * k) < 2e-4 for a, b in zip(antes, novo)): continue   # so arredondamento
            # os planos com desconto saem do mesmo preco: basta um aviso
            if not comparar(n + "|" + p2, f"{n}, {p2}", antes, [x * k for x in novo], desde, k != 1): break

    for chave, url, rxs in LER_FIXOS:
        if chave.startswith("Moeve") and dia >= "2027-01-01": continue   # a promocao acaba a 31/12/2026
        t = pagina(url, chave)
        if t is None: continue
        g = [re.search(r, t) for r in rxs]
        if not all(g): falhou(url, chave, "preço não encontrado na página"); continue
        novo = [num(m.group(1)) for m in g]; lido(url); print(f"- {chave}: {eur(novo)}")
        comparar(chave, chave, TC.valor(E, chave, TC.FIXOS[chave], dia), novo, dia)

    for nome, url, rx, sabido in VIGIAR:
        t = pagina(url, nome)
        if t is None: continue
        m = re.search(rx, t)
        if not m: falhou(url, nome, "preço não encontrado na página"); continue
        lido(url); print(f"- {nome} (só vigiar): {m.group(1)}")
        if num(m.group(1)) != sabido: uma_vez("vigiar " + nome, num(m.group(1)), f"{nome}: a página oficial passou a dizer {m.group(1)} €/kWh (dizia {eur([sabido])}). Confirmar a tabela.")

    t = pagina(UT, "Tesla (teslaligado.pt)")
    if t is not None:
        Z = ler_tesla(t); print(f"- Tesla: {len(Z)} estações")
        if len(Z) < 8: falhou(UT, "Tesla (teslaligado.pt)", "página mudou")
        else:
            lido(UT)
            for nome, v in Z.items():
                k = next((k for k in TC.TESLA if k in nome or nome in k or (k == "Loulé" and "Almancil" in nome)), None)
                if not k:
                    uma_vez("Tesla " + nome, v, f"Tesla: estação nova em {nome}, falta juntá-la à tabela."); continue
                a, b, m, o, h = TC.TESLA[k]; antes = list(TC.valor(E, "Tesla " + k, m + (o or [None, None]) + h, dia))
                if antes[4:] != v[4:] and antes[:4] == v[:4]:
                    lidas["Tesla " + k] = {"v": v, "desde": dia}; continue   # so mudaram as horas
                if antes[:4] == v[:4]: sinal.pop("Tesla " + k, None); continue
                if comparar("Tesla " + k, "Tesla " + k, antes[:4], v[:4], dia) and lidas.get("Tesla " + k): lidas["Tesla " + k]["v"] = v

    t = pagina(DGEG, "Lista da DGEG")
    if t is not None:
        x = t[t.find("NIPC Obs."):] if "NIPC Obs." in t else ""
        ids = {m.group(1): x[max(0, m.start() - 160):m.start()] for m in re.finditer(r"\b(\d{8,9}|[A-Z]\d{8}|HRB ?\d+|FN \w+)\b", x)}
        print(f"- DGEG: {len(ids)} CEME registados")
        if len(ids) < 30: falhou(DGEG, "Lista da DGEG", "página mudou")
        else:
            lido(DGEG); ja = E.get("dgeg")
            for i in sorted(set(ids) - set(ja or ids)):
                m = re.findall(r" \d{1,2} (\D.*?)$", ids[i]); avisos.append(f"CEME novo na lista da DGEG: {(m[-1] if m else ids[i][-80:])[:80]} ({i})")
            E["dgeg"] = sorted(set(ids) | set(ja or []))

    # Plan2Charge: so alarme. Guarda-se a diferenca para o nosso preco; avisa quando ela muda
    L = tentar(ler_p2c)
    for espera in (5, 20):   # de vez em quando responde com uma pagina de espera
        if isinstance(L, Exception): time.sleep(espera); L = tentar(ler_p2c)
    if isinstance(L, Exception):
        falhou(P2C, "Plan2Charge", f"{type(L).__name__} {L}")
    else:
        lido(P2C); print(f"- Plan2Charge: {len(L)} cartões")
        ja, nossos = E.get("p2c"), {}
        for c in TC.cartoes(dia):
            if c.get("e"): nossos[re.sub(r" \(ciclo.*", "", c["n"] + "|" + c["p"]).lower() + "|" + c["c"]] = c["e"]
        igual = lambda a, b: len(a) == len(b) and all(abs(x - y) < .0016 for x, y in zip(a, b))
        ano = int(dia[:4]); r0, r1 = TC.TAR.get(ano - 1), TC.TAR.get(ano)
        agora = {}
        for k, v in L.items():
            n, p, ci = k.split("|"); q = nossos.get(f"{n}|{p}".lower() + "|" + {"Diário": "d", "Semanal": "s"}.get(ci, ""))
            unico = ci == "único"
            # guarda-se sem as redes, que mudam todos os anos; em janeiro podem demorar a atualiza-las
            sem = lambda r: [round(x - (0 if unico or not r else y), 4) for x, y in zip(v, r[0] if r else v)] if not unico else v
            op = [sem(r1)] + ([sem(r0)] if r0 and dia[5:7] == "01" else [])
            ant = (ja or {}).get(k)
            agora[k] = next((ant for o in op if ant and igual(o, ant)), op[0])
            if ja is None or agora[k] == ant: continue
            if q and igual(v, q): continue   # mudou para o mesmo que nos temos
            nosso = f" Nós temos {eur(q)}." if q else ""
            avisos.append(f"Plan2Charge, {n} {p}: " + ("cartão novo, " if ant is None else "preço mudou para ") + f"{eur(v[:4])} €/kWh.{nosso}")
        E["p2c"] = {**(ja or {}), **agora}
    return avisos


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--avisar", action="store_true", help="manda o que mudou para a app ntfy")
    a = ap.parse_args()
    E, dia = TC.ler_estado(), datetime.date.today().isoformat()
    av = verificar(E, dia)
    with open(TC.LIDAS, "w", encoding="utf-8") as f: json.dump(E, f, ensure_ascii=False, indent=1, sort_keys=True); f.write("\n")
    print("\n".join(["", f"{len(av)} avisos:"] + av))
    if av and a.avisar:
        import atualizar_pt_es
        atualizar_pt_es._ntfy("Tarifas dos cartões: " + (f"{len(av)} novidades" if len(av) > 1 else "1 novidade"),
                              av[:8] + ([f"e mais {len(av) - 8}"] if len(av) > 8 else []), 3, ("credit_card",))
    return 0


if __name__ == "__main__":
    sys.exit(main())
