"""Tabela propria das tarifas de cada CEME (sem Plan2Charge).

Valores em EUR/kWh sem IVA, como cada CEME os publica: "tar": True quando ja incluem as tarifas de acesso as redes.
"desde": data em que o preco entra em vigor (podem estar varios, vale o ultimo ja em vigor).
"fonte": "oficial" = lido na pagina ou no PDF do proprio CEME; "comparador" = folha publica CEME Comparacao Precos
(Miguel Simao, licenca MIT); "imprensa" = noticia que cita a empresa; "plan2charge" = so a Plan2Charge o publica
(pedido do Joao, 27/12: juntar os que faltavam). "visto": dia dessa confirmacao.
"auto": True quando o verificar_ceme.py le o preco todos os dias. O que ele leu de diferente fica em tarifas_lidas.json
e vale por cima desta tabela, ate haver aqui um preco com data mais recente.
"""
import datetime, json, math, os

LIDAS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tarifas_lidas.json")

# ERSE, mobilidade eletrica em baixa tensao: [fora de vazio, vazio], e taxa EGME por carregamento
TAR = {2026: ([.1192, .0266], .1088), 2027: ([.0897, .0252], .0520)}
SITE = {"evio": "https://ceme.go-evio.com/pt/site-ceme", "edp": "https://www.edp.pt/particulares/servicos/mobilidade-eletrica/carregar-fora-de-casa/",
        "galp": "https://www.galp.com/pt/casa/system/files/2026-10/galp-electric-tabela-precos-descontos-1026.pdf",
        "gold": "https://goldenergy.pt/mobilidade-eletrica/", "iber": "https://www.iberdrola.pt/casa/mobilidade-eletrica/carregar-fora-casa",
        "miio": "https://www.miio.com/pt/prices/charging", "meo": "https://www.meoenergia.pt/mobilidade-eletrica",
        "atl": "https://echoboomer.pt/atlante-divulga-precos-carregar-carro-2207/", "p2c": "https://energy.plan2charge.app/", "evaz": "https://www.evaz.energy/solutions/plans/mobility"}


def t(nome, plano, precos, ciclo="d", tar=False, fonte="oficial", visto="2026-12-27", auto=False, r=0, url="", **k):
    """precos: [(desde, fora de vazio, vazio)]. ciclo: d diario, s semanal, ds os dois, '' simples."""
    return dict(n=nome, p=plano, precos=precos, ciclo=ciclo, tar=tar, fonte=fonte, visto=visto, auto=auto, r=r, url=url, **k)


def ler_estado():
    try:
        with open(LIDAS, encoding="utf-8") as f: return json.load(f)
    except (OSError, ValueError):
        return {}


def valor(E, chave, base, dia, desde=""):
    """Valores lidos na pagina oficial, se forem mais recentes do que os da tabela ("desde" = data destes)."""
    x = (E.get("lidas") or {}).get(chave)
    return tuple(x["v"]) if x and desde < x["desde"] <= dia else tuple(base)


A = "2026-01-01"
CEME = [
    t("Enable Mobility", "Tarifa Simples", [(A, .12, .12), ("2027-01-16", .135, .135)], "s", auto=True, url="https://www.enable-mobility.com/precos-de-carregamento"),
    t("Repsol", "Pessoas Singulares", [(A, .2868, .2868)], "", True, auto=True, url="https://www.repsol.pt/particulares/estrada/mobilidade-eletrica/"),
    t("GoldEnergy", "Não Clientes Goldenergy Comercialização", [(A, .2778, .2778)], "", True, auto=True, url=SITE["gold"]),
    t("GoldEnergy", "Clientes Goldenergy Comercialização", [(A, .2222, .2222)], "", True, auto=True, r=1, url=SITE["gold"]),
    t("GALP Electric", "Galp Electric Energia Verde", [("2026-10-01", .2895, .2149)], "ds", True, auto=True, url=SITE["galp"]),
    t("GALP Electric", "Cliente com plano de energia Galp (18% desconto)", [("2026-10-01", .2374, .1762)], "ds", True, auto=True, r=1, url=SITE["galp"]),
    t("eVaz Energy", "Plano Move Base", [(A, .2635, .169)], "ds", True, auto=True, url=SITE["evaz"]),
    t("eVaz Energy", "Plano Move HOME", [("2025-04-01", .2503, .1606)], "ds", True, "comparador", "2025-04-15", r=1, url=SITE["evaz"]),
    t("Factor Energia", "VE Card", [(A, .295, .19), ("2027-01-01", .2995, .2107)], "ds", True, auto=True, url="https://factorenergia.pt/servicos/cartao-mobilidade-eletrica/"),
    t("Via Verde", "Via Verde Electric by ECOCHOICE", [(A, .148, .148)], "ds", auto=True, url="https://www.viaverde.pt/particulares/via-verde/onde-e-como-usar/via-verde-electric"),
    t("Moeve (Cepsa)", "GOW", [("2026-09-01", .36, .27)], "d", True, auto=True, url="https://pt.moeveglobal.com/stfls/cepsa-pt/Ficheros/condicoes-comerciais-sep26.pdf"),
    # a pagina da Zunder nao deixa claro qual e a tensao de cada valor: conta o mais alto de cada periodo
    t("Zunder", "Tarifa CEME", [(A, .22, .214)], "d", at=.13, auto=True, url="https://www.zunder.com/pt-pt/utilizador-ve/"),
    # o Joao nao quer a miio (27/12): fica por marcar e nao se sugere
    t("miio", "miio, sem subscrição", [("2026-05-01", .27, .27)], "ds", at=0, auto=True, r=1, url=SITE["miio"]),
    t("miio", "miio one", [("2026-05-01", .20, .20)], "ds", at=0, auto=True, r=1, sub=4.99, url="https://www.miio.com/pt/miio-one"),
    t("MEO Energia", "Mobilidade Elétrica com Tarifa Fixa Outros Clientes", [(A, .5, .5)], "", True, r=1, url=SITE["meo"]),
    t("MEO Energia", "Mobilidade Elétrica com Tarifa Fixa Cliente MEO Energia e tem MEO M5e/M4e", [(A, .225, .225)], "", True, "comparador", "2026-08-08", r=1, url=SITE["meo"]),
    t("MEO Energia", "Mobilidade Elétrica com Tarifa Fixa Cliente MEO Energia e tem MEO M3/M2", [(A, .25, .25)], "", True, "comparador", "2026-08-08", r=1, url=SITE["meo"]),
    t("Prio", "Prio Electric (EUR/kWh)", [("2026-06-01", .1399, .1499)], "d", fonte="comparador", visto="2026-08-08", url="https://www.prio.pt/pt/mobilidade-eletrica/informacao-faturacao-uve_427.html"),
    t("EVIO", "EVIO", [("2025-06-01", .169, .169), ("2027-01-01", 0.179, 0.179)], "d", at=.15, fonte="comparador", visto="2027-01-01", url=SITE["evio"]),
    t("ACP", "ACP Electric by EVIO - não sócio ACP", [("2026-07-01", .169, .169), ("2027-01-01", 0.179, 0.179)], "d", at=.15, fonte="comparador", visto="2027-01-01", url="https://www.acp.pt/eletricos"),
    t("ACP", "ACP Electric by EVIO - sócio ACP", [("2026-07-01", .1506, .1506), ("2027-01-01", 0.16, 0.16)], "d", at=.15, fonte="comparador", visto="2027-01-01", r=1, url="https://www.acp.pt/eletricos"),
    # a pagina da EDP ficou em 0,2629, abaixo do que os comparadores ja davam em 2026 (0,2678): valem os comparadores e a pagina so se vigia
    t("EDP Comercial", "Cartão EDP Charge (Simples)", [("2026-07-01", .2629, .2629), ("2027-01-01", 0.2927, 0.2927)], "", True, "comparador", "2027-01-01", url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Bi-Horário)", [("2026-07-01", .2826, .1927), ("2027-01-01", 0.3089, 0.2106)], "d", True, "comparador", "2027-01-01", url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Simples) Associados UVE (10%)", [("2026-07-01", 0.2366, 0.2366), ("2027-01-01", 0.2634, 0.2634)], "", True, "comparador", "2027-01-01", r=1, url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Bi-Horário) Associados UVE (10%)", [("2026-07-01", .2543, .1734), ("2027-01-01", 0.278, 0.1895)], "d", True, "comparador", "2027-01-01", r=1, url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Simples) Clientes energia (20%)", [("2026-07-01", 0.2103, 0.2103), ("2027-01-01", 0.2342, 0.2342)], "", True, "comparador", "2027-01-01", r=1, url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Bi-Horário) Clientes energia (20%)", [("2026-07-01", .2261, .1542), ("2027-01-01", 0.2471, 0.1685)], "d", True, "comparador", "2027-01-01", r=1, url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Simples) Clientes energia / UVE (30%)", [("2026-07-01", 0.184, 0.184), ("2027-01-01", 0.2049, 0.2049)], "", True, "comparador", "2027-01-01", r=1, url=SITE["edp"]),
    t("EDP Comercial", "Cartão EDP Charge (Bi-Horário) Clientes energia / UVE (30%)", [("2026-07-01", .1978, .1349), ("2027-01-01", 0.2162, 0.1474)], "d", True, "comparador", "2027-01-01", r=1, url=SITE["edp"]),
    t("Charge2Go", "Eco Green", [("2024-04-01", .1697, .1697)], "ds", fonte="comparador", visto="2024-12-30", url="https://charge2go.pt/tarifarios/"),
    t("EZU", "Tarifário CEME", [("2025-11-26", .15, .15)], "d", fonte="comparador", visto="2025-11-26", url="https://www.ezu.pt/ceme"),
    t("Iberdrola", "Cartão Mobilidade Elétrica", [("2025-01-01", .2486, .2486)], "", True, "comparador", "2024-12-30", url=SITE["iber"]),
    t("Iberdrola", "Cliente Eletricidade Iberdrola", [("2025-01-01", .1989, .1989)], "", True, "comparador", "2024-12-30", r=1, url=SITE["iber"]),
    # Atlante: em AC conta como CEME (energia + tarifa do posto) em todas as redes, com ou sem assinatura; so nos rapidos, a partir
    # de 50 kW, ha preco unico, na rede dela e nas outras (fatura de um posto Iberdrola | bp pulse em plugnow.pt/preco-unico-atlante-vs-cartao-ceme)
    # a Go em AC so conta nos postos da Atlante (pedido do Joao, 27/12): nao ha confirmacao de que o desconto valha noutras redes
    t("Atlante", "myAtlante Go (AC)", [("2026-10-01", .10, .10), ("2027-01-01", .14, .14)], "s", fonte="imprensa", visto="2026-12-01", ac=1, op=["ATL"], r=1, sub=7.99, nota="em AC não fixa o preço, só baixa o da energia; a tarifa do posto paga-se à parte", url=SITE["atl"]),
    t("Atlante", "myAtlante (AC)", [("2026-10-01", .12, .12), ("2027-01-01", .15, .15)], "s", fonte="imprensa", visto="2026-12-01", ac=1, nota="em AC sem preço fixo: energia + tarifa do posto", url=SITE["atl"]),
    # so na Plan2Charge
    t("Enercom", "Tarifa CEME", [(A, .22, .17)], "d", True, "plan2charge", at=.1572, url=SITE["p2c"]),
    t("High Green Power", "Cartão CEME", [(A, .27, .27)], "d", fonte="plan2charge", url=SITE["p2c"]),
    t("EVIO", "Go.Charge by EVIO", [(A, .169, .169), ("2027-01-01", 0.179, 0.179)], "d", at=.1572, fonte="plan2charge", visto="2027-01-01", url=SITE["p2c"]),
    t("EVIO", "Hyundai Blue", [(A, .169, .169), ("2027-01-01", 0.179, 0.179)], "d", at=.1572, fonte="plan2charge", r=1, visto="2027-01-01", url=SITE["p2c"]),
    t("LUZiGÁS", "Tarifário Promocional Cliente CEME", [(A, .32, .32)], "", True, "plan2charge", url=SITE["p2c"]),
    t("LUZiGÁS", "Tarifário Promocional Cliente Casa e CEME", [(A, .26, .26)], "", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("MEO Energia", "Mobilidade Elétrica Colaboradores", [(A, .195, .195)], "", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("Atlante", "myAtlante Business (AC)", [(A, .08, .08), ("2027-01-01", 0.13, 0.13)], "s", fonte="plan2charge", ac=1, r=1, visto="2027-01-01", url=SITE["p2c"]),
    t("GALP Electric", "Galp Electric Energia Verde Plano Mobilidade Elétrica & Solar sem Wallbox (18% desconto)", [(A, .237, .176)], "ds", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("GALP Electric", "Galp Electric Energia Verde Plano Mobilidade Elétrica & Solar com Wallbox (20% desconto)", [(A, .232, .172)], "ds", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("GALP Electric", "Plano Frota Corporate (14% desconto)", [(A, .226, .168)], "ds", True, "plan2charge", r=1, at=.1572, url=SITE["p2c"]),
    t("EDP Comercial", "Cartão EDP Charge Frota (Simples)", [(A, .268, .268)], "", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("EDP Comercial", "Cartão EDP Charge Frota (Simples) Clientes Energia", [(A, .214, .214)], "", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("EDP Comercial", "Cartão EDP Charge (Bi-Horário) Frota", [(A, .283, .193)], "d", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("EDP Comercial", "Cartão EDP Charge (Bi-Horário) Frota Clientes Energia", [(A, .226, .154)], "d", True, "plan2charge", r=1, url=SITE["p2c"]),
    t("EDP Comercial", "Cartão EDP Charge (Simples) Colaboradores (25%)", [(A, .201, .201), ("2027-01-01", 0.22, 0.22)], "", True, "plan2charge", r=1, visto="2027-01-01", url=SITE["p2c"]),
]


# precos unicos que se leem na pagina oficial: Continente (normal, rapido, ultrarrapido, desconto do talao), GoldEnergy (clientes, nao clientes)
FIXOS = {"Continente": (.35, .41, .45, .10), "Moeve preço único": (.50,), "GoldEnergy Tudo Incluído": (.55, .75)}


def _fixos(dia, E):
    n27 = dia >= "2027-01-01"
    dc = lambda v, k0=0: [{"t": "E", "v": v, "pt": "DC", "k0": k0}]
    esc = lambda ops, *L: [dict({"t": "E", "v": v, "op": ops, "pt": pt, "k0": a, "k1": b}) for pt, a, b, v in L]   # escaloes de potencia
    L = {k: valor(E, k, v, dia) for k, v in FIXOS.items()}
    ca, cr, cu, ct = L["Continente"]
    cnt = lambda d: [{"t": "E", "v": round(v - d, 2), "op": ["CNT"], **k} for v, k in ((ca, {"pt": "AC"}), (cr, {"pt": "DC", "k1": 120}), (cu, {"pt": "DC", "k0": 120.01}))]
    U = "https://feed.continente.pt/plug-charge"
    f = lambda n, p, c, url="", **k: dict(dict(n=n, p=p, f=c, sub=0, q=0, r=0, url=url, fonte="oficial", visto="2026-12-27", auto=True), **k)
    CF = dict(url="https://custofinal.blogspot.com/", fonte="comparador", visto="2026-12-18", auto=False)   # blogue "Preços (finais) kWh Portugal"
    ZU, DC = ["ZUP", "ZUN"], [("DC", 0, 50), ("DC", 50.01, 180), ("DC", 180.01, 9999)]
    d3 = lambda ops, *v: esc(ops, *[(*x, y) for x, y in zip(DC, v)])
    moeve = [f("Moeve (Cepsa)", "App gow, preço único nos postos Moeve (até)", d3(["CPS"], *L["Moeve preço único"] * 3), "https://pt.moeveglobal.com/stfls/cepsa-pt/Ficheros/condicoes-gerais-da-promocao-opc-ceme-moeve-260831.pdf")] if not n27 else []
    # roaming e marcas de carros. E: €/kWh, F: por carga, T: por minuto a partir de d0 segundos, so no horario h
    e = lambda pt, v, **k: dict({"t": "E", "v": v, "pt": pt}, **k)
    m = lambda pt, v, d0=0, h=None, **k: dict({"t": "T", "v": v, "pt": pt}, **({"d0": d0} if d0 else {}), **({"h": h} if h else {}), **k)
    p2 = lambda n, p, c, sub=0, q=1: f(n, p, c, SITE["p2c"], fonte="plan2charge", auto=False, sub=sub, q=q, r=1)
    BMW, IO = {"op": ["HRZ", "ATL", "EDP", "IOY"]}, {"op": ["IOY"]}
    vw = [e("AC", .34), m("AC", .07, 12600, ["08:00", "23:00"]), e("DC", .54), m("DC", .15, 5400)]
    marcas = [
        p2("BMW / Mini", "Charging Active. Apenas parceiros: Powerdot, Atlante, EDP e Ionity", [e("AC", .39, **BMW), m("AC", .05, 10800, ["08:00", "21:00"], **BMW), e("DC", .53, **BMW), m("DC", .10, 3600, **BMW)], 4.99, 0),
        p2("Mercedes me", "Charge M. Parceiro: Ionity", [e("AC", .41), m("AC", .05), e("DC", .59), m("DC", .10, 2700), e("DC", .49, **IO), m("DC", .10, 2700, **IO)], 4.9),
        p2("Mercedes me", "Charge L. Parceiro: Ionity", [e("AC", .31), m("AC", .05), e("DC", .49), m("DC", .10, 2700), e("DC", .44, **IO), m("DC", .10, 2700, **IO)], 12.9),
        p2("Porsche", "Charging Service", [e("AC", .34), m("AC", .20, 14400), e("DC", .54), m("DC", .20, 3600)]),
        p2("Porsche", "Charging Service Plus. Parceiro: Ionity", [e("AC", .19), m("AC", .20, 21600, ["08:00", "23:59"]), e("DC", .44), m("DC", .20, 3600), {"t": "E", "v": .39, "op": ["IOY", "IBD"]}], 16.99),
        p2("Audi", "Charging Pro", vw, 14.99), p2("Elli", "Premium", vw, 17.99),
        p2("Elli", "Base", [{"t": "F", "v": .39}, e("AC", .34), m("AC", .04), e("DC", .41, k1=50), m("DC", .13, 3600, k1=50), e("DC", .54, k0=50.01, k1=150), m("DC", .13, 3600, k0=50.01, k1=150),
                            e("DC", .63, k0=150.01), m("DC", .20, 2400, k0=150.01, k1=300), m("DC", .26, 2400, k0=300.01), e("DC", .79, **IO)]),
        p2("eSolutions Charging", "Aplicam-se taxas de inactividade", [{"t": "F", "v": .9}, e("AC", .71), e("DC", .62)]),
        p2("ChargePoint", "Taxas de estacionamento ao minuto incluídas", [e("AC", .5), m("AC", .0123), e("DC", .65), m("DC", .1233)]),
        p2("EDP Charge", "Associados UVE", [e("DC", .47, op=["EDP"])], q=0),
        p2("Atlante", "myAtlante Business", [e("DC", .49, op=["ATL"])], q=0),
    ]
    return moeve + marcas + [
        # preco direto do operador, so nos postos dele; onde a MOBI.E publica o preco de cartao bancario ja aparece em "Sem cartao"
        f("Zunder", "App Zunder, sem assinatura", [{"t": "E", "v": .59, "op": ZU, "pt": "DC", "k0": 100}], **CF),
        f("Zunder", "Easy", [{"t": "E", "v": .51, "op": ZU, "pt": "DC", "k0": 100}], **CF, sub=1.99, r=1),
        f("Zunder", "Pro", [{"t": "E", "v": .42, "op": ZU, "pt": "DC", "k0": 100}], **CF, sub=11.99, r=1),
        f("Enable Mobility", "App MyEnable nos postos Enable", [{"t": "E", "v": .53, "op": ["ENB"], "pt": "DC"}], **CF),
        f("Iberdrola | bp pulse", "cartão bancário no posto", d3(["FCT"], .60, .75, .80), **CF),
        f("EVIO", "App EVIO nos postos Iberdrola | bp pulse", d3(["FCT"], .60, .70, .74), **CF),
        f("Telpark", "App Telpark", [{"t": "E", "v": .59, "op": ["EPK"], "pt": "AC"}] + d3(["EPK"], .64, .67, .67), **CF),
        f("Continente", "App Cartão Continente", cnt(0), U),
        f("Continente", "com talão de compras de 30 €", cnt(ct), U, r=1, cond=f"talão de 30 € de compras, {f'{ct:.2f}'.replace('.', ',')} €/kWh devolvidos em saldo no Cartão Continente"),
        f("Atlante", "myAtlante", dc(.60 if n27 else .55, 50), SITE["atl"], fonte="imprensa", visto="2026-12-01", auto=False),
        f("Atlante", "myAtlante Go", dc(.54 if n27 else .49, 50), SITE["atl"], fonte="imprensa", visto="2026-12-01", auto=False, sub=7.99, r=1),
        f("GoldEnergy", "Tudo Incluído, não clientes", dc(L["GoldEnergy Tudo Incluído"][1]), SITE["gold"]),
        f("GoldEnergy", "Tudo Incluído, clientes", dc(L["GoldEnergy Tudo Incluído"][0]), SITE["gold"], r=1),
        dict(n="Tesla", p="App Tesla, sem assinatura", ts="o", sub=0, q=0, r=0, fonte="imprensa", visto="2026-12-15", auto=True, url="https://teslaligado.pt/superchargers-portugal.html"),
        dict(n="Tesla", p="App Tesla, com assinatura", ts="m", sub=11.99, q=0, r=1, fonte="imprensa", visto="2026-12-15", auto=True, url="https://teslaligado.pt/superchargers-portugal.html"),
    ]


# Superchargers: lat, lng, preco de membro [min, max], preco de outros carros [min, max], horas do preco minimo.
# So se conhecem o minimo, o maximo e as horas mais baratas; fora delas conta-se o maximo.
TESLA = {
    "Mealhada": (40.373, -8.4796, [.19, .41], [.27, .58], [22, 8]), "Fátima": (39.6355, -8.6884, [.20, .46], [.30, .69], [22, 8]),
    "Alcácer do Sal": (38.3918, -8.5138, [.28, .33], [.38, .46], [22, 18]), "Loulé": (37.0976, -7.998, [.24, .52], [.39, .83], [22, 9]),
    "Alcantarilha": (None, None, [.23, .45], [.37, .72], [4, 8]), "Matosinhos": (41.2081, -8.6884, [.20, .50], [.31, .79], [0, 10]),
    "Castelo Branco": (39.8066, -7.5157, [.23, .42], [.33, .60], [22, 10]), "Ribeira de Pena": (41.5034, -7.801, [.38, .38], [.51, .51], [0, 24]),
    "Guarda": (40.5589, -7.2309, [.29, .50], [.41, .71], [0, 9]), "Montemor-o-Novo": (38.6456, -8.2478, [.28, .33], [.40, .47], [22, 18]),
    "Caldas da Rainha": (39.4031, -9.1482, [.21, .48], [.31, .72], [22, 8]), "Rio Tinto": (41.1754, -8.5657, [.24, .49], None, [0, 10]),
}


def cartoes(dia=None):
    """Lista de cartoes no formato do outros.json, com os precos em vigor no dia."""
    dia = dia or datetime.date.today().isoformat()
    E = ler_estado(); visto = E.get("visto") or {}
    tar, egme = TAR.get(int(dia[:4])) or TAR[max(TAR)]
    out = []
    for c in CEME:
        vig = [p for p in c["precos"] if p[0] <= dia]
        if not vig: continue
        d, f, v = max(vig)
        f, v = valor(E, c["n"] + "|" + c["p"], (f, v), dia, d)
        if not c["tar"]: f, v = f + tar[0], v + tar[1]
        base = {k: c[k] for k in ("n", "r", "fonte", "visto", "auto", "url")}
        # sem periodo na energia mas com redes a parte, o preco final muda na mesma com o vazio
        for ci in c["ciclo"] or " ":
            p = c["p"] + (f" (ciclo {'diário' if ci == 'd' else 'semanal'})" if len(c["ciclo"]) > 1 else "")
            out.append(dict(base, p=p, c=ci.strip(), e=[round(f, 4), round(v, 4)], iec=.001, at=c.get("at", egme), idx=0,
                            ac=c.get("ac", 0), sub=c.get("sub", 0), **{k: c[k] for k in ("nota", "op") if k in c}))
    out += _fixos(dia, E)
    for c in out: c["visto"] = max(c["visto"], visto.get(c["url"], "")) if c["auto"] else c["visto"]
    return out


def tesla(lat, lng, nome, dia=None):
    dia, E = dia or datetime.date.today().isoformat(), ler_estado()
    for k, (a, b, m, o, h) in TESLA.items():
        if (a and math.hypot((lat - a) * 111.2, (lng - b) * 85) < 1) or (not a and k in nome):
            z = valor(E, "Tesla " + k, m + (o or [None, None]) + h, dia)
            return {"m": list(z[:2]), "o": list(z[2:4]) if z[2] is not None else None, "h": [x * 60 for x in z[4:]]}
    return None
