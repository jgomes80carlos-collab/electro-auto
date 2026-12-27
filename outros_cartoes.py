#!/usr/bin/env python3
"""Compara o preco da Electroverse com o de outros cartoes, posto a posto.

Fontes (lidas uma vez por dia):
  - tarifas de cada cartao: tabela da Plan2Charge (tarifarios CEME de OCarroEletrico.com);
  - tarifa do operador em cada posto: MOBI.E (data.mobie.pt).
As opcoes Electroverse da Plan2Charge ficam sempre de fora.

Cartoes indexados ao OMIE (Ynerluz, LUZiGAS e MEO Energia): conta feita na pagina com a tarifa do operador (MOBI.E)
e o preco OMIE de 15 em 15 minutos (omie.json, lido em cada corrida de dados.tiagofelicia.pt, CC BY 4.0).

Grava outros.json e outros.js ao lado do index.html e acrescenta o outros.js a pagina.
Nao altera mais nada. Se uma fonte falhar, fica tudo como estava.

Uso: python outros_cartoes.py --site cf/site/index.html
"""
import argparse, csv, datetime, hashlib, io, json, math, os, re, sys, time, urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

P2C = "https://energy.plan2charge.app/"
MOBIE = "https://data.mobie.pt/data/"
ENERGIA = ("https://dados.tiagofelicia.pt/data/", "https://raw.githubusercontent.com/tiagofelicia/dados-energia/main/data/")
FORA = re.compile(r"electroverse|octopus", re.I)   # nunca entram na comparacao
# marcas de carros: so para quem tem esse carro ou contrato
MARCA = re.compile(r"porsche|audi|bmw|mini|mercedes|elli|hyundai", re.I)
RESERVADO = re.compile(r"frota|fleet|business|colaborador|associad|s[oó]cio acp|clientes?\b", re.I)
ABERTO = re.compile(r"n[aã]o (s[oó]cio|clientes?)|cliente ceme", re.I)


def baixar(url, tenta=3):
    for k in range(tenta):
        try:
            q = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
            with urllib.request.urlopen(q, timeout=90) as r:
                return r.read(64 * 1024 * 1024)
        except Exception as e:
            erro = e
            time.sleep(5 * (k + 1))
    raise RuntimeError(f"{url}: {erro}")


def baixar_energia(caminho):
    """Le um ficheiro de dados.tiagofelicia.pt; se o site falhar, le a copia no GitHub."""
    try:
        return baixar(ENERGIA[0] + caminho, 2).decode("utf-8-sig")
    except RuntimeError:
        return baixar(ENERGIA[1] + caminho, 2).decode("utf-8-sig")


def ler_omie(txt):
    """{quarto de hora (epoch/900): EUR/MWh em Portugal}. So precos ja publicados: as estimativas vem sem preco de Espanha."""
    out = {}
    for x in csv.reader(io.StringIO(txt)):
        if x and x[0].startswith("TABELA_"):
            break
        if len(x) < 11 or not x[8] or not x[9] or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", x[10]):
            continue
        t = datetime.datetime.strptime(x[10], "%Y-%m-%d %H:%M").replace(tzinfo=datetime.timezone.utc)
        out[int(t.timestamp()) // 900] = float(x[8])
    return out


def ler_perdas(txt):
    """{(mes, dia, minuto em que o quarto de hora comeca, hora de Portugal): (perdas BT, perdas MT)}, em fracao."""
    meses = {m: i + 1 for i, m in enumerate("jan fev mar abr mai jun jul ago set out nov dez".split())}
    out = {}
    for l in txt.splitlines():
        c = l.split(";")
        m = re.fullmatch(r"(\d+)/(\w{3})/\d{4}", c[0])
        if not m or len(c) < 5 or m.group(2) not in meses:
            continue
        h, mi = c[2].split(":")
        mt, bt = (round(float(v.replace(",", ".")) - 1, 5) for v in c[3:5])
        out[(meses[m.group(2)], int(m.group(1)), int(h) * 60 + int(mi) - 15)] = (bt, mt)
    return out


def gravar_omie(pasta):
    """omie.json: precos OMIE desde ha 3 dias e perdas da rede ate daqui a 3 dias, por quarto de hora (UTC)."""
    from zoneinfo import ZoneInfo
    fo, q0 = os.path.join(pasta, "omie.json"), int(time.time()) // 86400 * 96 - 3 * 96
    velho = {}
    if os.path.exists(fo):   # no inicio do ano o ficheiro da fonte recomeca: aproveita os dias que ja tinhamos
        try:
            v = json.load(open(fo, encoding="utf-8"))
            velho = {v["q0"] + i: x for i, x in enumerate(v["p"]) if x is not None}
        except (ValueError, KeyError):
            pass
    precos = {**velho, **ler_omie(baixar_energia("omie/omie_recentes.csv"))}
    fim = max((q for q in precos if q >= q0), default=None)
    if fim is None or fim * 900 < time.time() - 86400:
        raise RuntimeError("sem precos OMIE recentes")
    lx, ano, perdas = ZoneInfo("Europe/Lisbon"), datetime.date.today().year, None
    for a in (ano, ano - 1):   # sem o perfil do ano novo, serve o do ano anterior
        try:
            perdas = ler_perdas(baixar_energia(f"regulado/Perdas_calculadas_{a}_TF.csv"))
            if len(perdas) > 30000: break
        except RuntimeError as e:
            print(f"  aviso: perdas de {a} nao lidas ({e})")
    b, m = [], []
    for q in range(q0, q0 + 7 * 96):
        d = datetime.datetime.fromtimestamp(q * 900, lx)
        x = (perdas or {}).get((d.month, d.day, d.hour * 60 + d.minute)) or (0.1531, 0.0713)   # medias do ano
        b.append(x[0]); m.append(x[1])
    novo = {"q0": q0, "p": [precos.get(q) for q in range(q0, fim + 1)], "b": b, "m": m}
    open(fo, "w", encoding="utf-8").write(json.dumps(novo, separators=(",", ":"), allow_nan=False))
    print(f"OMIE: precos publicados ate {datetime.datetime.fromtimestamp((fim + 1) * 900, lx):%d/%m %H:%M}.")


def euros(t):
    m = re.search(r"-?\d+(?:[.,]\d+)?", t or "")
    return float(m.group(0).replace(",", ".")) if m else None


def raiz(xml):
    """Le o XML; se vier outra coisa (pagina de erro ou de bloqueio), diz o que veio."""
    try:
        return ET.fromstring(xml)
    except ET.ParseError as e:
        t = xml.decode("utf-8", "replace")
        titulo = re.search(r"<title[^>]*>([^<]*)", t, re.I)
        txt = re.sub(r"\s+", " ", re.sub(r"<(script|style).*?</\1>|<[^>]+>", " ", t, flags=re.S | re.I)).strip()
        raise RuntimeError(f"a Plan2Charge nao devolveu a tabela ({e}; {len(xml)} bytes; titulo: {titulo.group(1).strip() if titulo else '-'}; texto: {txt[:200]})")


def ler_ceme(xml):
    """Tarifas CEME, sem IVA: energia (com acesso as redes), IEC e ativacao. Junta BT e MT do mesmo cartao."""
    grupos = {}
    for e in raiz(xml).iter("Entry"):
        g = lambda k: (e.findtext(k) or "").strip()
        nome, plano, ciclo = g("CEME"), g("Tarifario"), g("Ciclo")
        if not nome or FORA.search(nome + " " + plano):
            continue
        ch, va, at, iec = (euros(g(k)) for k in ("Cheias", "Vazio", "TarifadeActivacao", "IEC"))
        if ch is None or va is None or not 0 < ch < 2 or not 0 < va < 2:
            continue
        x = grupos.setdefault((nome, plano, ciclo), {"n": nome, "p": plano, "c": {"Diário": "d", "Semanal": "s"}.get(ciclo, ""),
            "at": at or 0, "iec": iec or 0, "idx": int(g("Tipo") == "Indexado"), "bundle": g("Bundle").upper() == "TRUE", "e": {}})
        for nv in (g("NiveldeTensao") or "BT").split("/"):   # tarifa repetida: fica a mais cara
            x["e"][nv] = max(x["e"].get(nv, [0, 0]), [ch, va])
        x["at"] = max(x["at"], at or 0)
    out = []
    varios = Counter((n, p) for n, p, _ in grupos)
    for (n, p, ciclo), x in grupos.items():
        e = x["e"]
        # A MOBI.E ja nao publica o nivel de tensao do posto: usa-se o preco mais alto dos dois (nunca promete poupanca a mais)
        x["e"] = max(e.values())
        if varios[(n, p)] > 1 and ciclo:
            x["p"] = f"{p} (ciclo {ciclo.lower()})"
        x["ac"] = int("(AC)" in p)
        t = f"{n} {p}"
        x["r"] = int(x.pop("bundle") or bool(MARCA.search(t)) or bool(RESERVADO.search(t) and not ABERTO.search(t)))
        out.append(x)
    return out


def ler_fixos(txt):
    """Cartoes de preco fixo (roaming), com IVA, no formato OCPI."""
    out = []
    for x in json.loads(txt):
        nome, plano = str(x.get("ceme") or "").strip(), str(x.get("tarifario") or "").strip()
        if x.get("country") != "PT" or not nome or FORA.search(nome + " " + plano):
            continue
        comps, ok = [], True
        for el in x.get("ocpi") or []:
            r = el.get("restrictions") or {}
            if set(r) - {"party_id", "power_type", "min_power", "max_power", "min_duration", "max_duration", "start_time", "end_time"}:
                ok = False   # restricao desconhecida: melhor nao mostrar do que mostrar errado
            for c in el.get("price_components") or []:
                if c.get("type") not in ("FLAT", "ENERGY", "TIME"):
                    ok = False
                    continue
                d = {"t": c["type"][0], "v": float(c["price"])}
                if r.get("party_id"): d["op"] = str(r["party_id"]).split("-")
                elif nome == "Atlante": d["op"] = ["ATL"]
                elif nome == "EDP Charge": d["op"] = ["EDP"]
                if r.get("power_type"): d["pt"] = r["power_type"][:2]
                for a, b in (("min_power", "k0"), ("max_power", "k1"), ("min_duration", "d0"), ("max_duration", "d1")):
                    if r.get(a) is not None: d[b] = float(r[a])
                if r.get("start_time") and r.get("end_time"): d["h"] = [r["start_time"], r["end_time"]]
                comps.append(d)
        if not ok or not any(c["t"] == "E" for c in comps):
            continue
        en = [c for c in comps if c["t"] == "E"]
        geral = any("op" not in c for c in en)
        sub, t = euros(str(x.get("subscricao") or "")) or 0, f"{nome} {plano}"
        out.append({"n": nome, "p": plano, "f": comps, "sub": sub,
                    "q": int(geral and nome != "GoldEnergy"),  # sem lista de operadores: confirmar se o posto aceita
                    "r": int(bool(sub or (geral and nome != "GoldEnergy") or MARCA.search(t) or (RESERVADO.search(t) and not ABERTO.search(t))))})
    # quem tem preco fixo em DC usa a tarifa CEME so em AC
    return out


def cartoes():
    c = ler_ceme(baixar(P2C + "ceme.php"))
    try:
        c += ler_ceme(baixar(P2C + "missing_ceme.php"))
    except Exception as e:
        print(f"  aviso: tarifas complementares nao lidas ({e})")
    f = ler_fixos(baixar(P2C + "flat_ceme.php").decode("utf-8", "replace"))
    if len(c) < 30 or len(f) < 5:
        raise RuntimeError(f"tabela da Plan2Charge com formato inesperado ({len(c)} CEME, {len(f)} fixos)")
    dc = {x["n"] for x in f if any(k["t"] == "E" and k.get("pt") == "DC" for k in x["f"])}
    for x in c:
        if x["n"] in dc: x["ac"] = 1
    vistos, out = {}, []
    for x in c + f:
        k = x["n"] + "|" + x["p"]
        if k in vistos:   # duas versoes da mesma tarifa: fica a mais cara
            if "e" in x and "e" in vistos[k] and x["e"] > vistos[k]["e"]:
                vistos[k].update(x)
            continue
        vistos[k] = x
        out.append(x)
    assert not any(FORA.search(x["n"] + x["p"]) for x in out)
    return out


def metros(a, b, c, d):
    return math.hypot((a - c) * 111200, (b - d) * 111200 * math.cos(math.radians(a)))


def ler_pts(html):
    i = html.find("const PTS=")
    if i < 0:
        raise SystemExit("Nao encontrei a lista de postos na pagina.")
    return json.JSONDecoder().raw_decode(html[i + len("const PTS="):])[0]


def chave(p):
    return f"{p[0]}|{p[12]:.5f}|{p[13]:.5f}"


FICHA = {"Mennekes": "T2", "CCS": "CCS", "CHAdeMO": "CHAdeMO"}


def cruzar(P, S, T):
    """Para cada posto do site: operador, rede e tarifas do operador por ficha."""
    cod = re.compile(r"[A-Z]{3}-\d{5}")
    por, grelha = {}, defaultdict(list)
    for s in S:
        if s.get("lat") is None or s.get("lng") is None:
            continue
        por.setdefault(s["code"], s); por.setdefault(s["name"], s)
        grelha[(round(s["lat"] * 500), round(s["lng"] * 500))].append(s)

    def perto(p, r):
        a, b, o = round(p[12] * 500), round(p[13] * 500), []
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for s in grelha.get((a + i, b + j), ()):
                    d = metros(p[12], p[13], s["lat"], s["lng"])
                    if d <= r: o.append((d, s))
        return sorted(o, key=lambda x: x[0])

    # aprende que nome na Electroverse corresponde a que operador na MOBI.E
    par, viz = defaultdict(Counter), []
    for p in P:
        m = cod.search(str(p[0])); s = por.get(m.group(0)) if m else None
        if s and metros(p[12], p[13], s["lat"], s["lng"]) > 300: s = None
        v = perto(p, 75); viz.append((s, v))
        if s: par[p[4]][s["partyId"]] += 1
        elif v and v[0][0] < 5: par[p[4]][v[0][1]["partyId"]] += 1
    certo = {o: {k for k, n in c.items() if n >= 3 and n >= .02 * sum(c.values()) or n >= .3 * sum(c.values())} for o, c in par.items()}

    sets, idx, out, cont = [], {}, {}, Counter()
    def conj(comps):
        k = json.dumps(comps)
        if k not in idx: idx[k] = len(sets); sets.append(comps)
        return idx[k]
    for p, (s, v) in zip(P, viz):
        if s:
            L = [s]; cont["codigo"] += 1
        else:
            L = [x for d, x in v if d <= 25 and x["partyId"] in certo.get(p[4], ())] or \
                [x for d, x in v if x["partyId"] in certo.get(p[4], ())][:1]
            if not L:
                cont["sem par"] += 1; continue
            L = [x for x in L if x["partyId"] == L[0]["partyId"]]
            cont["coordenadas"] += 1
        f = defaultdict(set)
        for x in L:
            t = T["stations"].get(x["code"]) or T["stations"].get(x["name"]) or {}
            for k in x.get("sockets") or []:
                tipo = FICHA.get(k.get("connector")); n = re.search(r"(\d+)$", str(k.get("evse") or ""))
                if not tipo or not n: continue
                si = next((v_ for k_, v_ in t.items() if k_.isdigit() and int(k_) == int(n.group(1))), None)
                if si is None or not 0 <= si < len(T["sets"]): continue
                comps = [[c["plan"][0], {"charge": "c", "kWh": "k", "min": "m"}[c["unit"]], c["price"], c.get("after") or 0, c.get("until")]
                         for c in T["sets"][si] if c.get("unit") in ("charge", "kWh", "min") and c.get("plan") in ("regular", "adhoc")]
                if comps: f[tipo].add(conj(comps))
        cont["com tarifa" if f else "so operador"] += 1
        reg = 1 if p[12] < 34 else 2 if p[13] < -20 else 0   # Madeira, Acores, continente
        out[chave(p)] = [L[0]["partyId"], int(any(x.get("mobieNetwork") for x in L)), reg, {k: sorted(v_) for k, v_ in f.items()}]
    return sets, out, cont


JS = r"""/* Outros cartoes: compara a Electroverse com outros cartoes em cada posto. Gerado por outros_cartoes.py. */
(()=>{
const X=window.EVX;if(!X||!X.obd||!X.pop||!X.opOk)return;
const {S,sv,XV,curva}=X.obd,$=s=>document.getElementById(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=v=>v.toLocaleString('pt-PT',{minimumFractionDigits:2,maximumFractionDigits:2})+' €';
const IVA=[1.23,1.22,1.16],MIN=0.05; // continente, Madeira, Açores; diferença mínima para contar
let D=null,R=new Map(),CC=new Map(),CT='';
const chave=r=>r[0]+'|'+(+r[12]).toFixed(5)+'|'+(+r[13]).toFixed(5);
const id=c=>c.n+'|'+c.p,AH={n:'Sem cartão',p:'pagamento no posto',ah:1,r:0};
const lzi=c=>c.idx&&/^(luzig|ynerluz|meo)/i.test(c.n); // os indexados têm a sua comparação (Indexados)
// tarifas da própria IONITY em Portugal (app IONITY, com IVA; ionity.eu, dez/2026). A Plan2Charge só as tem para Espanha.
// São preços «a partir de»: nos postos em que a tarifa da IONITY na MOBI.E é a mais alta somam-se 0,05 €/kWh (app: 0,59 em Albergaria, 0,64 em Leiria)
const IOT=[{t:'T',v:.1,op:['IOY'],d0:3600,h:['06:00','22:00']}],IOA=[['App, sem subscrição',.59,0],['Motion',.44,5.99],['Power',.37,11.99],['Motion 365 (59,99 €/ano)',.46,5],['Power 365 (119,99 €/ano)',.38,10]]
  .map(([p,v,sub])=>({n:'IONITY',p,f:[{t:'E',v,op:['IOY'],pt:'DC'},...IOT],sub,q:0,r:+!!sub,io:1}));
const ioCara=x=>((x[3].CCS||[]).some(i=>D.sets[i].some(c=>c[0]==='a'&&c[1]==='k'&&c[2]>.53)));
const todos=()=>[AH,...D.cartoes.filter(c=>!lzi(c))];
const usa=c=>Array.isArray(S.oc)?S.oc.includes(id(c)):!c.r;
let UC=null,UK=null;const usados=()=>{if(!UC||UK!==S.oc){UK=S.oc;UC=todos().filter(usa)}return UC};
// indexados que contam para o preço mais baixo (os três aparecem sempre na comparação Indexados); a MEO só serve a clientes MEO
const IXN=[['Ynerluz','pré-pago, qualquer pessoa pode pedir'],['LUZiGÁS','o contrato escolhido em Indexados'],['MEO Energia','só para clientes MEO e MEO Energia']];
const usaIx=n=>Array.isArray(S.ixc)?S.ixc.includes(n):n!=='MEO Energia';

// ---- mesma simulação da app: carro, perdas e conector
let CKO=null; // carro pedido por quem chama (rota, «onde carregar o Kia»); senão, o escolhido
const carro=()=>CKO||(XV[S.car]?S.car:XV[($('rcar')||{}).value]?$('rcar').value:'ford');
const subs=()=>{try{return JSON.parse(localStorage.getItem('ev-f2')||'{}').sub||{}}catch(e){return {}}};
const desc=(r,s)=>r[4]==='Powerdot'&&s.pd?.25:r[4]==='IONITY'&&s.io?.38:0;
function fichas(r,s){const d=1-desc(r,s),p0=r[7]==null?null:r[7]*d,px=r[8]!=null?r[8]*d:p0;
  if(Array.isArray(r[17])&&r[17].length)return r[17].map(c=>({f:c[0]||'?',kw:+c[1]||0,p:c[2]==null?null:c[2]*d,fee:+c[3]||0,mn:+c[4]||0}));
  const pc=[...new Set(String(r[6]||'').split(';').map(Number).filter(v=>v>0))].sort((a,b)=>b-a),mx=+r[5]||0,L=[],k=(kw,p)=>({f:kw>22?'DC':'AC',kw,p,fee:+r[9]||0,mn:+r[10]||0});
  pc.forEach(kw=>L.push(k(kw,p0)));
  if(mx&&!pc.includes(mx))L.unshift(k(mx,pc.length?px:p0));
  if(!L.length)L.push(k(0,p0));
  if(mx>22&&!L.some(c=>c.f==='AC'))L.push(k(22,px));
  return L}
const eDC=c=>['CCS','CHAdeMO','CCS1','DC'].includes(c.f)||(c.f!=='T2'&&c.f!=='AC'&&c.kw>22);
const serve=(c,V)=>!V.pl||c.f==='AC'||c.f==='DC'||V.pl.includes(c.f);
function carga(ck,dc,kw){const V=XV[ck],l=S.loss[ck],a=Math.max(0,Math.min(99,S.sa)),b=Math.max(a+1,Math.min(100,S.sb));let h=0,E=0;
  for(let s=a;s<b;s++){const q=Math.min(1,b-s),e=V.kwh*q/100,pw=Math.max(1,Math.min(dc?curva(V.dc,s+q/2):V.ac,kw||(dc?50:11))),
    i=e*(1+(dc?(pw<=50?l[3]:l[4]):(pw<=3.7?l[0]:pw<=11?l[1]:l[2]))/100);h+=i/pw;E+=i}return {E,h}}
const CG=new Map();
const cargaC=(dc,kw)=>{const ck=carro(),k=ck+dc+'|'+kw;let v=CG.get(k);if(!v)CG.set(k,v=carga(ck,dc,kw));return v};

// ---- horas de vazio (hora de Portugal continental)
const lx=new Intl.DateTimeFormat('en-GB',{timeZone:'Europe/Lisbon',weekday:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
const verao=d=>{const p=new Intl.DateTimeFormat('en-GB',{timeZone:'Europe/Lisbon',timeZoneName:'longOffset'}).formatToParts(d).find(x=>x.type==='timeZoneName').value;return /\+01/.test(p)};
function vazio(c,dia,m,ver){ // m = minutos desde a meia-noite
  if(c==='d')return m<480||m>=1320;
  if(c!=='s')return false;
  if(dia==='Sun')return true;
  if(dia==='Sat')return ver?m<540||(m>=840&&m<1200)||m>=1320:m<570||(m>=780&&m<1110)||m>=1320;
  return m<420}
let INI=null; // hora de início escolhida (ms); null = agora
const ini=()=>INI!=null&&INI>Date.now()-9e5?INI:Date.now();
const FV=new Map();
function fracVazio(c,h,ti=Date.now()){if(!c)return 0;const n=Math.max(1,Math.min(288,Math.ceil(h*12))),t0=Math.floor(ti/3e5),k=c+n+'|'+t0;if(FV.has(k))return FV.get(k);
  let v=0;const ver=verao(new Date(ti));for(let i=0;i<n;i++){const p={};lx.formatToParts(new Date(t0*3e5+(i+.5)*h*36e5/n)).forEach(x=>p[x.type]=x.value);if(vazio(c,p.weekday,+p.hour*60+ +p.minute,ver))v++}
  FV.set(k,v/n);return v/n}

// ---- custo com cada cartão
const parte=(a,b,m)=>Math.max(0,Math.min(m,b==null?Infinity:b)-a); // minutos do escalão que a carga apanha
function operador(comps,pl,E,m){let t=0,ha=false,en=false;for(const [p,u,v,a,b] of comps){if(p!==pl)continue;ha=true;
  if(u==='c')t+=v;else if(u==='m')t+=v*parte(a,b,m);else{en=true;t+=v*E*parte(a,b,m)/m}}return ha?{t,en}:null}
function hora(h,ini,dur,ti){ // fração do tempo [ini, ini+dur] (min) dentro do horário
  if(!h)return 1;const q=s=>+s.slice(0,2)*60+ +s.slice(3,5),a=q(h[0]),b=q(h[1]),p={};lx.formatToParts(new Date(ti)).forEach(x=>p[x.type]=x.value);
  const t0=+p.hour*60+ +p.minute+ini;let n=0;for(let i=0;i<20;i++){const t=(t0+(i+.5)*dur/20)%1440;if(a<=b?t>=a&&t<=b:t>=a||t<=b)n++}return n/20}
function fixo(c,op,dc,kw,E,m,ti=Date.now()){const L=c.f.filter(k=>(!k.op||k.op.includes(op))&&(!k.pt||k.pt===(dc?'DC':'AC'))&&(k.k0==null||kw>=k.k0)&&(k.k1==null||kw<=k.k1));
  const so=t=>{const a=L.filter(k=>k.t===t),b=a.filter(k=>k.op);return b.length?b:a};
  const en=so('E');if(!en.length)return null;let t=en[0].v*E;const f=so('F');if(f.length)t+=f[0].v;
  so('T').forEach(k=>{const a=(k.d0||0)/60,d=parte(a,k.d1!=null?k.d1/60:null,m);if(d>0)t+=k.v*d*hora(k.h,a,d,ti)});return t}
// tarifa do operador (OPC) nesta ficha, sem IVA; várias tomadas do mesmo tipo com tarifas diferentes: conta a mais cara
function opc(fs,c,pl,E,m){const nomes=c.f==='DC'?['CCS','CHAdeMO']:c.f==='AC'?['T2']:[c.f==='CCS1'?'CCS':c.f],tf=nomes.map(n=>fs[n]).find(v=>v&&v.length)||[];
  let w=null;for(const i of tf){const o=operador(D.sets[i],pl,E,m);if(!o)return null;if(w==null||o.t>w)w=o.t}return w}
// custo de E kWh em m minutos com o cartão k; a parte em vazio é a da carga de h horas que começa em ti
function custoK(x,c,k,E,m,h,ti,reg_,ah){const [op,rede,reg]=x,dc=eDC(c),iv=IVA[reg];
  if(k.ah)return ah==null?null:ah*iv;
  if(k.f){const t=k.n==='GoldEnergy'&&!rede?null:fixo(k,op,dc,c.kw,E,m,ti);return t!=null&&k.io&&ioCara(x)?t+.05*E:t}
  if(!rede||reg_==null||(k.ac&&dc))return null;
  const v=fracVazio(k.c,h,ti);return (reg_+E*(k.e[0]*(1-v)+k.e[1]*v+k.iec)+k.at)*iv}
function precos(r,c,ti=Date.now()){ // [{c,t}] por ordem de preço, para a ficha c
  const x=R.get(chave(r));if(!x)return [];const {E,h}=cargaC(eDC(c),c.kw),m=h*60,reg_=opc(x[3],c,'r',E,m),ah=opc(x[3],c,'a',E,m),out=[];
  for(const k of usados()){const t=custoK(x,c,k,E,m,h,ti,reg_,ah);if(t!=null&&isFinite(t))out.push({c:k,t})}
  return out.sort((a,b)=>a.t-b.t)}
const ev=(r,c)=>{if(c.p==null||r[14]===0)return null;const {E,h}=cargaC(eDC(c),c.kw);return E*c.p+c.fee+c.mn*h*60};
function melhorFicha(r,s){const V=XV[carro()];let b=null,j0=-1;fichas(r,s).forEach((c,j)=>{if(!serve(c,V))return;const t=ev(r,c),h=cargaC(eDC(c),c.kw).h;if(t!=null&&(!b||t<b.t-1e-9||(Math.abs(t-b.t)<1e-9&&h<b.h))){b={c,t,h};j0=j}
  });if(!b){const L=fichas(r,s),j=L.findIndex(c=>serve(c,V));if(j>=0){b={c:L[j],t:null};j0=j}}return b?{...b,j:j0}:null}
const assina=()=>[carro(),S.sa,S.sb,JSON.stringify(S.loss),JSON.stringify(S.oc||0),JSON.stringify(subs()),Math.floor(Date.now()/3e5)].join('|');
function ganho(r){const a=assina();if(a!==CT){CT=a;CC=new Map();CG.clear();FV.clear()}
  if(CC.has(r))return CC.get(r);const b=melhorFicha(r,subs());let g=null;if(b&&b.t!=null){const p=precos(r,b.c)[0];if(p)g=b.t-p.t}CC.set(r,g);return g}

// ---- indexados ao OMIE: Ynerluz, LUZiGÁS e MEO Energia (€/kWh sem IVA)
// Ynerluz (pré-pago, ciclo diário): (1+perdas médias) × (OMIE médio do dia no período + 0,02) + 0,025 + redes
// LUZiGÁS (ciclo semanal): (OMIE médio das horas em que o carro está ligado + margem e custos do sistema) × (1+perdas) + redes
// MEO Energia (desde 07/10/2026): (OMIE de cada quarto de hora + custos de gestão) × (1+perdas) + 0,035, nunca abaixo de 0, + redes (ciclo diário)
let O=null,OT=0;
const Q=9e5,IEC=.001,YN={k:.02,ceme:.025,b:.1531,m:.0713,at:.1572},MEO={cg:.00765,k:.035};
const LZ={f:['Como na fatura de fev/2026',.04],c:['Só cartão (K 0,05)',.0683],k:['Só cartão (K 0,01)',.0283],h:['Luz de casa e cartão',.0233]};
const TAR={2026:{b:[.1192,.0266],m:[.0812,.0157],eg:.1088},2027:{b:[.0897,.0252],m:[.0576,.0149],eg:.052}}; // ERSE: [fora de vazio, vazio] e taxa EGME
const tar=d=>TAR[d.slice(0,4)]||TAR[2027];
const ld=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/Lisbon',year:'numeric',month:'2-digit',day:'2-digit'}),QM=new Map();
function qi(q){let v=QM.get(q);if(!v){const t=new Date(q*Q),p={};lx.formatToParts(t).forEach(x=>p[x.type]=x.value);const m=+p.hour*60+ +p.minute;
  QM.set(q,v={d:ld.format(t),v:+vazio('d',p.weekday,m),s:+vazio('s',p.weekday,m,verao(t))})}return v}
// preço de um quarto de hora; se ainda não saiu, vale o da mesma hora do último dia publicado (e fica marcado como estimativa)
function om(q){for(let k=0;k<4;k++){const v=O.p[q-O.q0-96*k];if(v!=null)return {v:v/1000,e:k>0}}return null}
const perda=(n,q)=>{const v=O[n][q-O.q0];return v??(n==='b'?YN.b:YN.m)};
function mediasDia(){const s={};O.p.forEach((v,i)=>{if(v==null)return;const x=qi(O.q0+i),k=x.d+x.v;(s[k]=s[k]||[0,0])[0]+=v/1000;s[k][1]++});O.md=s}
function medDia(q){for(let k=0;k<4;k++){const x=qi(q-96*k),a=O.md[x.d+x.v];if(a&&a[1]>=(x.v?32:50))return {v:a[0]/a[1],e:k>0}}return null}
const FT=new Map(),IM=new Map();
function fatias(dc,kw){const ck=carro(),k=[ck,dc,kw,S.sa,S.sb,JSON.stringify(S.loss)].join('|');if(FT.has(k))return FT.get(k); // [hora do meio, kWh] em bocados de 5 min, com a curva do carro
  const V=XV[ck],l=S.loss[ck],a=Math.max(0,Math.min(99,S.sa)),b=Math.max(a+1,Math.min(100,S.sb)),L=[];let h=0;
  for(let s=a;s<b;s++){const q=Math.min(1,b-s),pw=Math.max(1,Math.min(dc?curva(V.dc,s+q/2):V.ac,kw||(dc?50:11))),i=V.kwh*q/100*(1+(dc?(pw<=50?l[3]:l[4]):(pw<=3.7?l[0]:pw<=11?l[1]:l[2]))/100),d=i/pw,n=Math.ceil(d*12);
    for(let j=0;j<n;j++)L.push([h+(j+.5)*d/n,i/n]);h+=d}
  if(FT.size>300)FT.clear();FT.set(k,L);return L}
function indexados(r,c,ti){ // [{n,t,mt,op,en,at,e}] com IVA: t = baixa tensão, mt = média tensão
  const x=R.get(chave(r));if(!O||!x||!x[1])return null;const dc=eDC(c),{E,h}=cargaC(dc,c.kw),iv=IVA[x[2]],op=opc(x[3],c,'r',E,h*60);if(op==null)return null;
  const F=fatias(dc,c.kw).map(([a,e])=>[Math.floor((ti+a*36e5)/Q),e]),mg=(LZ[S.lzg]||LZ.f)[1],eg=tar(ld.format(new Date(ti))).eg;
  const conta=n=>{const mk=[n,carro(),dc,c.kw,ti,S.sa,S.sb,mg,JSON.stringify(S.loss)].join('|');if(IM.has(mk))return IM.get(mk);if(IM.size>900)IM.clear();const v=contaIx(n);IM.set(mk,v);return v};
  const contaIx=n=>{let y=0,ye=false,w=0,we=false,o=0,p=0,k=0,l=0,le=false;
    for(const [q,e] of F){const a=medDia(q),i=qi(q),T=tar(i.d)[n];if(!a)return null;ye=ye||a.e;y+=e*((1+YN[n])*(a.v+YN.k)+YN.ceme+T[i.v]+IEC);
      const z=om(q);if(!z)return null;we=we||z.e;w+=e*(Math.max(0,(z.v+MEO.cg)*(1+perda(n,q))+MEO.k)+T[i.v]+IEC)}
    for(let q=Math.floor(ti/36e5)*4,z=Math.floor((ti+h*36e5-1)/36e5)*4+4;q<z;q++){const a=om(q);if(!a)return null;le=le||a.e;o+=a.v;p+=perda(n,q);k++}
    for(const [q,e] of F){const i=qi(q);l+=e*((o/k+mg)*(1+p/k)+tar(i.d)[n][i.s]+IEC)}
    return {y,l,w,ye,le,we}};
  const b=conta('b'),m=conta('m');if(!b||!m)return null;
  const f=(n,en,em,at,e)=>({n,t:(op+en+at)*iv,mt:(op+em+at)*iv,op:op*iv,en:en*iv,at:at*iv,e,kw:en*iv/E});
  return [f('Ynerluz',b.y,m.y,YN.at,b.ye),f('LUZiGÁS',b.l,m.l,eg,b.le),f('MEO Energia',b.w,m.w,eg,b.we)].sort((a,b)=>a.t-b.t)}
const hm=t=>new Date(t).toLocaleTimeString('pt-PT',{timeZone:'Europe/Lisbon',hour:'2-digit',minute:'2-digit'});
function quando(t){const a=ld.format(new Date()),d=ld.format(new Date(t)),n=Math.round((Date.parse(d)-Date.parse(a))/864e5);return (n===0?'às ':n===1?'amanhã às ':n===-1?'ontem às ':d.slice(8)+'/'+d.slice(5,7)+' às ')+hm(t)}
const fimOmie=()=>(O.q0+O.p.length)*Q;
let BH=false; // "Hora mais barata" ligado: mostra a melhor hora de cada cartão
function maisBarata(r,c){const B={},n0=Date.now(); // melhor início nas próximas 24 h, por cartão; as horas sem OMIE publicado contam como estimativa
  for(let t=n0;t<=n0+864e5;t=(Math.floor(t/18e5)+1)*18e5)for(const k of indexados(r,c,t)||[]){const b=B[k.n];if(!b)B[k.n]={n:k.n,t,v:k.t,e:k.e,a:k.t,ja:true};else if(k.t<b.v-.01)Object.assign(b,{t,v:k.t,e:k.e,ja:false})}
  return Object.values(B).sort((x,y)=>x.v-y.v)}
const melhorHora=(r,c)=>{const L=maisBarata(r,c);return L.length?'<div class="ix-r">'+L.map(k=>`<button type="button" data-ix="t" ${k.ja?'':`data-t="${k.t}"`}><span>${k.n}: <b>${k.ja?'agora é a hora mais barata':quando(k.t)}</b><small>${k.ja?'nas próximas 24 h':`poupas ${eur(k.a-k.v)} face a agora`}${k.e?' · estimativa':''}</small></span><b>${eur(k.v)}</b></button>`).join('')+'</div>':''};
const dur=h=>{const m=Math.round(h*60);return m<60?m+' min':Math.floor(m/60)+' h'+(m%60?' '+m%60+' min':'')};
function corpoIx(r,sel){const L=fichas(r,subs()),j=sel??jBest(r),c=L[j];if(!c||!O)return '';
  const ti=ini(),V=indexados(r,c,ti);if(!V)return '';
  const h=cargaC(eDC(c),c.kw).h,te=ev(r,c),p=t=>String(t).padStart(2,'0'),d=ld.format(new Date(ti)),mg=LZ[S.lzg]?S.lzg:'f';
  return `<b>Indexados ao OMIE</b> <small>${esc(c.f)} ${c.kw?c.kw+' kW':''}, ${S.sa}→${S.sb} %</small>`+
    `<div class="ix-h"><label>Início<input type="datetime-local" class="ix-i" value="${d}T${hm(ti)}"></label><div>Fim <b>${quando(ti+h*36e5).replace(/^às /,'')}</b> · ${dur(h)} a carregar</div></div>`+
    `<div class="oc-bt"><button type="button" data-ix="a">Agora</button><button type="button" data-ix="b" aria-pressed="${BH}">Hora mais barata</button></div>${BH?melhorHora(r,c):''}`+
    '<ol>'+V.map(k=>{const df=te==null?null:te-k.t;return `<li><span>${k.n} ${k.n[0]==='M'?'<small>só para clientes MEO e MEO Energia</small>':''}<small>posto ${eur(k.op)} + energia ${eur(k.en)} + ativação ${eur(k.at)}</small>${k.e?'<small class="ix-e">Estimativa: o OMIE dessas horas ainda não saiu</small>':''}</span><b>${eur(k.t)}${df==null||Math.abs(df)<.005?'':`<small class="${df>0?'oc-b':'oc-c'}">${df>0?'−':'+'}${eur(Math.abs(df))}</small>`}</b></li>`}).join('')+'</ol>'+
    `<label class="ix-m">O meu contrato LUZiGÁS<select class="ix-s">${Object.entries(LZ).map(([k,v])=>`<option value="${k}" ${k===mg?'selected':''}>${v[0]}</option>`).join('')}</select></label>`+
    `<div class="oc-n">${te==null?'':'Electroverse: '+eur(te)+'. '}Com IVA e redes, contando baixa tensão. Se o posto for de média tensão: ${V.map(k=>k.n+' '+eur(k.mt)).join(', ')}. Preços OMIE publicados até ${quando(fimOmie()).replace(/^às /,'hoje às ')}; os do dia seguinte saem ao início da tarde. Fontes: tarifa do posto da <a href="https://data.mobie.pt/" target="_blank" rel="noopener">MOBI.E</a>, OMIE por <a href="https://dados.tiagofelicia.pt/" target="_blank" rel="noopener">Tiago Felícia</a> (CC BY 4.0).</div>`}
const melhorIx=(r,sel)=>{const c=fichas(r,subs())[sel??jBest(r)],v=c&&indexados(r,c,ini()),k=v&&(v.find(k=>usaIx(k.n))||v[0]);return k?k.n+' '+eur(k.t):''};
const lerOmie=()=>fetch('omie.json',{cache:'no-cache'}).then(x=>x.ok?x.json():null).then(j=>{if(!j||!j.p||!j.p.length)return;O=j;OT=Date.now();IM.clear();BV++;mediasDia()}).catch(()=>{});
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'&&Date.now()-OT>36e5)lerOmie().then(()=>D&&refaz())});

// ---- o mais barato de todos: em cada ficha, o cartão com o menor custo total da carga (Electroverse, outros cartões e indexados)
let BV=0,SG='',SGok=false,BM=new Map(),BT=Date.now(),SUB={};
// a assinatura muda com as escolhas e de 15 em 15 min (vazio e OMIE); calcula-se uma vez por tarefa do browser
function sig(){if(SGok)return SG;SGok=true;queueMicrotask(()=>SGok=false);SUB=subs();
  const g=[S.sa,S.sb,JSON.stringify(S.loss),JSON.stringify(S.oc||0),JSON.stringify(S.ixc||0),S.lzg,JSON.stringify(SUB),BV,Math.floor(Date.now()/9e5)].join('~');
  if(g!==SG){SG=g;BM=new Map();BT=Date.now();CG.clear();FV.clear();UC=null}return SG}
// opções para a ficha c, da mais barata para a mais cara; com custos iguais fica a Electroverse
function tudo(r,c,ti){const L=[],t=ev(r,c);if(t!=null)L.push({n:'Electroverse',ev:1,t});
  precos(r,c,ti).forEach(k=>L.push({n:k.c.n,k:k.c,t:k.t}));
  // na Madeira e nos Açores a fórmula do OMIE não está confirmada: lá os indexados não decidem o preço principal
  if(!((R.get(chave(r))||[])[2]))(indexados(r,c,ti)||[]).forEach(k=>{if(usaIx(k.n))L.push({n:k.n,ix:k,t:k.t})});
  return L.sort((a,b)=>Math.abs(a.t-b.t)<.005?(b.ev||0)-(a.ev||0)||a.t-b.t:a.t-b.t)}
const completa=(c,j,o)=>{const {E,h}=cargaC(eDC(c),c.kw);return {...o,c,j,E,h,pe:o.t/E,zero:!!o.ev&&c.p===0}};
function porFicha(r,ck){sig();const a=ck||carro(),k0=CKO;let m=BM.get(a);if(!m)BM.set(a,m=new Map());let v=m.get(r);if(v)return v;
  CKO=a;try{v=fichas(r,SUB).map((c,j)=>{const o=tudo(r,c,BT)[0];return o?completa(c,j,o):null})}finally{CKO=k0}m.set(r,v);return v}
// o melhor do posto; sem ficha que sirva no carro, vale a mais barata de todas
function best(r,ck){const L=porFicha(r,ck);if(L.b!==undefined)return L.b;const V=XV[ck||carro()];
  const m=F=>L.reduce((b,o)=>o&&F(o)&&(!b||o.t<b.t-1e-9||(Math.abs(o.t-b.t)<1e-9&&o.h<b.h))?o:b,null);return L.b=m(o=>serve(o.c,V))||m(()=>true)}
const jBest=r=>{const b=best(r)||melhorFicha(r,subs());return b?b.j:-1};
// a mesma opção em €/kWh, ativação e €/min, para cargas com outra energia (rotas e registos)
function linha(r,o,ck,ti=BT){if(o.ln)return o.ln;const c=o.c,k0=CKO;if(o.ev)return o.ln={p:c.p,fee:c.fee,mn:c.mn};
  CKO=ck||carro();try{const x=R.get(chave(r)),{E,h}=o,m=h*60,iv=IVA[x[2]],
    f=(e,n)=>o.ix?opc(x[3],c,'r',e,n)*iv+o.ix.at+o.ix.kw*e:custoK(x,c,o.k,e,n,h,ti,opc(x[3],c,'r',e,n),opc(x[3],c,'a',e,n)),
    t=f(E,m),p=f(E+1,m)-t,mn=f(E,m+1)-t,fee=t-p*E-mn*m,z=v=>Math.abs(v)<5e-4?0:v;
    return o.ln=fee<-5e-4||mn<-1e-6||p<0?{p:t/E,fee:0,mn:0}:{p,fee:z(fee),mn:Math.max(0,Math.abs(mn)<1e-5?0:mn)}}finally{CKO=k0}}
// cartões para registar um carregamento na ficha j: os mais baratos e, sempre, a Electroverse
function cartoesDe(r,j,ck){const k0=CKO;sig();CKO=ck||carro();try{const c=fichas(r,SUB)[j];if(!c)return [];const L=tudo(r,c,Date.now()),n=L.slice(0,8);const e=L.find(o=>o.ev);if(e&&!n.includes(e))n.push(e);
  return n.map(o=>({n:o.n+(o.k&&o.k.p?' ('+o.k.p+')':''),...linha(r,completa(c,j,o),CKO,Date.now())}))}finally{CKO=k0}}
// preço principal na ficha aberta, para a ficha do carro e a hora escolhidas
const cab=(p,r,j)=>{const g=p.querySelector('.xpg'),c=fichas(r,subs())[j];if(!g||!c||!X.cab)return;const o=tudo(r,c,ini())[0];X.cab(g,r,o?completa(c,j,o):null,INI!=null&&ini()===INI?quando(INI):'')};

// ---- no posto
const data=()=>D.dia.split('-').reverse().slice(0,2).join('/');
function corpo(r,sel){if(assina()!==CT)ganho(r);const L=fichas(r,subs()),j=sel??jBest(r),c=L[j];if(!c)return '';
  const x=R.get(chave(r)),te=ev(r,c),ps=precos(r,c,ini());
  const nome=`<b>💳 Outros cartões</b> <small>${esc(c.f)} ${c.kw?c.kw+' kW':''}, ${INI!=null&&ini()===INI?'se começares '+quando(INI):'se carregares agora'}</small>`;
  if(!ps.length)return nome+`<div class="oc-n">${porque(r)||'Sem preços de outros cartões para esta ficha.'}</div>`;
  const p=ps[0],df=te==null?null:te-p.t;
  let h=nome+(df==null?'':df>=MIN?`<div class="oc-m oc-v">Mais barato com ${esc(p.c.n)}: poupas ${eur(df)} face à Electroverse${p.c.q?' (se o posto aceitar este cartão)':''}</div>`:df<=-MIN?`<div class="oc-m">✅ A Electroverse é a mais barata: ${eur(-df)} menos do que a melhor alternativa</div>`:`<div class="oc-m">Custa praticamente o mesmo que a Electroverse</div>`);
  h+='<ol>'+ps.slice(0,3).map(k=>{const d=te==null?null:te-k.t;return `<li><span>${esc(k.c.n)} <small>${esc(k.c.p)}${k.c.sub?', '+eur(k.c.sub)+'/mês não incluídos':''}${k.c.q?' · ⚠️ confirma na app se aceita este posto':''}</small></span><b>${eur(k.t)}${d==null||Math.abs(d)<.005?'':`<small class="${d>0?'oc-b':'oc-c'}">${d>0?'−':'+'}${eur(Math.abs(d))}</small>`}</b></li>`}).join('')+'</ol>';
  h+=`<div class="oc-n">${te==null?'':'Electroverse: '+eur(te)+'. '}Estimativa com IVA, para a carga acima. ${x&&x[1]&&!Object.keys(x[3]).length?porque(r)+' Só entram os cartões de preço fixo. ':''}Comparei ${ps.length} ${ps.length===1?'opção':'opções'} de "Os meus cartões" (Mais › Preços). Fontes: <a href="https://plan2charge.app/" target="_blank" rel="noopener">Plan2Charge</a>, <a href="https://data.mobie.pt/" target="_blank" rel="noopener">MOBI.E</a>, ${data()}.</div>`;
  return h}
// ---- escolha da ficha, no topo do posto: vale para as três comparações
const nomeF=c=>`${c.f==='T2'?'Tipo 2':c.f}${c.kw?' '+String(c.kw).replace('.',',')+' kW':''}`;
const melhorDe=(r,c)=>tudo(r,c,ini())[0]||null;
// ---- sugestão: assinaturas que baixam o preço nesta ficha e que ainda não estão escolhidas
const ASS=[['pd','Powerdot',.25,1.99],['io','IONITY',.38,11.99]],MARCAS=/bmw|mini|mercedes|porsche|audi|elli|hyundai/i;
function sugere(r,c){const o=tudo(r,c,ini())[0],x=R.get(chave(r)),L=[];if(!o)return '';const {E,h}=cargaC(eDC(c),c.kw),SB=subs();
  const te=ev(r,c);if(te!=null)for(const [k,op,d,sub] of ASS)if(r[4]===op&&!SB[k])L.push({n:'assinatura '+op+' da Electroverse',sub,t:te-E*c.p*d,b:'e:'+k});
  if(x)for(const k of todos())if(k.sub>0&&!usa(k)&&!k.q&&!MARCAS.test(k.n)&&!/365/.test(k.p)){const t=custoK(x,c,k,E,h*60,h,ini(),opc(x[3],c,'r',E,h*60),null);if(t!=null&&isFinite(t))L.push({n:k.n+' '+k.p,sub:k.sub,t,b:'c:'+id(k)})}
  const B=L.filter(k=>o.t-k.t>=MIN).sort((a,b)=>a.t+a.sub-b.t-b.sub).slice(0,3);if(!B.length)return '';
  return `<div class="as"><b>Mais barato com assinatura</b>${B.map(k=>{const g=o.t-k.t,n=Math.ceil(k.sub/g-1e-9);return `<div><span>${esc(k.n)} <small>${eur(k.sub)}/mês · ${n<=1?'compensa logo nesta carga':`compensa a partir de ${n} cargas destas por mês`}</small></span><b>${eur(k.t)}<small>menos ${eur(g)}</small></b><button type="button" data-as="${esc(k.b)}">Já tenho</button></div>`}).join('')}</div>`}
document.addEventListener('click',e=>{const b=e.target.closest&&e.target.closest('[data-as]');if(!b)return;const p=b.closest('.xp'),[t,v]=[b.dataset.as[0],b.dataset.as.slice(2)];
  if(t==='e'){const c=$('sub'+v);if(c){c.checked=true;c.dispatchEvent(new Event('change',{bubbles:true}))}}
  else{S.oc=[...todos().filter(usa).map(id),v];sv();if($('oc-l'))lista();refaz()}
  if(p)setTimeout(()=>{const j=selF(p,VI.get(p.querySelector('.oc').dataset.k)),i=p.querySelector('.xc input:checked');if(i){p.dataset.fi=j;i.dispatchEvent(new Event('change',{bubbles:true}))}else refazPop(p)},0)});
function corpoFi(r,sel){const V=XV[carro()],j=sel??jBest(r),vi=new Set();
  const L=fichas(r,subs()).map((c,i)=>({c,i})).filter(({c,i})=>{const k=[c.f,c.kw,c.p,c.fee,c.mn].join('|');if(!serve(c,V)||(vi.has(k)&&i!==j))return false;vi.add(k);return true}).map(o=>({...o,m:melhorDe(r,o.c)}));
  if(!L.length)return '';const mn=Math.min(...L.map(o=>o.m?o.m.t:Infinity));
  return `<span class="fi-t">Ficha</span><div class="fi-l">${L.map(o=>`<button type="button" data-fi="${o.i}" aria-pressed="${o.i===j}"><b>${esc(nomeF(o.c))}</b><small>${dur(cargaC(eDC(o.c),o.c.kw).h)}${o.m?' · desde '+eur(o.m.t):''}</small>${L.length>1&&o.m&&o.m.t===mn?'<em>mais barata</em>':''}</button>`).join('')}</div>`+(L.some(o=>o.i===j)?sugere(r,fichas(r,subs())[j]):'')}
const selF=(p,r)=>{if(p.dataset.fi!=null)return +p.dataset.fi;const j=jBest(r);return j<0?undefined:j};
const melhorOc=(r,sel)=>{const c=fichas(r,subs())[sel??jBest(r)],k=c&&precos(r,c,ini())[0];return k?k.c.n+' '+eur(k.t):''};
const VI=new Map(),pop0=X.pop;
X.pop=r=>{const h=pop0(r);if(!D)return h;try{const k=chave(r);VI.set(k,r);const b=corpo(r),x=corpoIx(r);if(!b)return h;const fi=corpoFi(r);
  const t=(fi?`<div class="fi" data-k="${esc(k)}">${fi}</div>`:'')+`<div class="oc" data-k="${esc(k)}" data-r="${esc(melhorOc(r))}">${b}</div>`+`<div class="oc ix" data-k="${esc(k)}" data-r="${esc(melhorIx(r))}">${x||semIx(r)}</div>`,i=h.indexOf('<div class="xocw"');return i<0?h+t:h.slice(0,i)+t+h.slice(i)}catch(e){console.warn('outros cartões',e);return h}};
// porque não há preço com outros cartões ou indexados neste posto
function porque(r){const x=R.get(chave(r));return !x?'Não encontrei este posto na MOBI.E, por isso não sei a tarifa do operador.':!x[1]?'Este posto está fora da rede MOBI.E: os cartões da rede não funcionam aqui.':!Object.keys(x[3]).length?'O operador não publica na MOBI.E a tarifa deste posto. Sem ela, não dá para calcular o custo com estes cartões.':''}
const semIx=r=>`<div class="oc-n">${O?porque(r)||'Sem preço indexado para esta ficha.':'Os preços OMIE não estão disponíveis agora.'}</div>`;
// volta a fazer as contas das comparações com a ficha e a hora escolhidas
function refazPop(p){p.querySelectorAll('.oc,.fi').forEach(o=>{const r=VI.get(o.dataset.k);if(!r)return;const v=selF(p,r);if(o.classList.contains('fi')){o.innerHTML=corpoFi(r,v);return}const ix=o.classList.contains('ix');o.innerHTML=ix?corpoIx(r,v)||semIx(r):corpo(r,v);
    const em=o.closest('.xsec')&&o.closest('.xsec').querySelector('summary em');if(em)em.textContent=ix?melhorIx(r,v):melhorOc(r,v)});
  const o=p.querySelector('.oc'),r=o&&VI.get(o.dataset.k);if(r)cab(p,r,selF(p,r)??0)}
// hora de parede em Portugal (AAAA-MM-DDTHH:MM) para ms
function lisboa(s){const u=Date.parse(s+':00Z');return isNaN(u)?null:verao(new Date(u))?u-36e5:u}
document.addEventListener('change',e=>{const i=e.target,p=i&&i.closest&&i.closest('.xp');if(!p)return;
  if(i.type==='radio'&&i.closest('.xc')){p.dataset.fi=i.value;refazPop(p)}
  else if(i.classList.contains('ix-i')){INI=lisboa(i.value);BH=false;refazPop(p)}
  else if(i.classList.contains('ix-s')){S.lzg=i.value;sv();refazPop(p);refaz()}},true);
document.addEventListener('click',e=>{const t=e.target.closest&&e.target.closest('[data-fi]:not(.xp)'),p=t&&t.closest('.xp');if(!p)return;
  const v=t.dataset.fi,i=[...p.querySelectorAll('.xc input[type=radio]')].find(x=>x.value===v&&!x.disabled);p.dataset.fi=v;
  if(i&&!i.checked){i.checked=true;i.dispatchEvent(new Event('change',{bubbles:true}))}else refazPop(p);const n=p.querySelector(`.fi [data-fi="${v}"]`);if(n)n.focus({preventScroll:true})});
document.addEventListener('click',e=>{const t=e.target.closest&&e.target.closest('[data-ix]'),p=t&&t.closest('.xp');if(!p)return;
  const x=t.dataset.ix;if(x==='a'){INI=null;BH=false}else if(x==='t')INI=+t.dataset.t||null;
  else{const r=VI.get(t.closest('.ix').dataset.k),c=fichas(r,subs())[selF(p,r)??0],m=c&&maisBarata(r,c)[0];if(!m)return;BH=true;INI=m.ja?null:m.t}
  refazPop(p)});

// ---- filtro e "Os meus cartões"
const ok0=X.opOk;X.opOk=r=>ok0(r)&&(!S.ocf||!D||(ganho(r)||0)>=MIN);
const refaz=()=>{const e=$('na');if(e)e.dispatchEvent(new Event('change'))};
const css=document.createElement('style');css.textContent=`.oc{margin:0 0 8px;padding:8px;border:1px solid var(--line);border-radius:10px;background:var(--card);font-size:13px}.oc small{color:var(--mute);font-weight:400}.oc ol{list-style:none;margin:6px 0;padding:0}.oc li{display:flex;gap:8px;justify-content:space-between;padding:5px 0;border-top:1px solid var(--line)}.oc li span{min-width:0;overflow-wrap:anywhere}.oc li b{flex:none;text-align:right;white-space:nowrap}.oc li b small{display:block}.oc small.oc-b,.oc .oc-v{color:#1a7f37}.oc small.oc-c{color:#cf222e}html[data-theme=dark] .oc small.oc-b,html[data-theme=dark] .oc .oc-v{color:#4ac26b}html[data-theme=dark] .oc small.oc-c{color:#ff7b72}.oc-m{font-weight:700;margin-top:4px}.oc-n{color:var(--mute);font-size:12px}.ix-h{margin:8px 0;color:var(--mute);font-size:12px}.ix-h div{margin-top:6px}.ix-h b{color:var(--ink);font-size:16px}.ix li small{display:block}.as{margin:10px 0 4px;padding:10px 12px;border:1px solid var(--bd);border-radius:12px;font-size:13.5px}.as>div{display:grid;grid-template-columns:1fr auto;gap:4px 10px;align-items:start;margin-top:8px}.as small{display:block;color:var(--mute);font-weight:400;font-size:12px}.as div>b{text-align:right;white-space:nowrap}.as button{grid-column:1/-1;justify-self:start;min-height:36px;padding:0 12px;font:inherit;font-size:13px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.fi{margin:4px 0 8px}.fi-t{font-size:13px;color:var(--mute)}.fi-l{display:flex;flex-wrap:wrap;gap:8px;margin-top:4px}.fi-l button{flex:1 1 120px;min-width:0;min-height:48px;padding:6px 10px;font:inherit;text-align:left;border:1.5px solid var(--bd);border-radius:12px;background:var(--bg);color:var(--ink);cursor:pointer}.fi-l button[aria-pressed=true]{border-color:var(--p);box-shadow:inset 0 0 0 1px var(--p)}.fi-l b,.fi-l small,.fi-l em{display:block}.fi-l b{font-size:14.5px}.fi-l small{font-size:12px;color:var(--mute)}.fi-l em{font-style:normal;font-size:12px;font-weight:600;color:#1a7f37}html[data-theme=dark] .fi-l em{color:#4ac26b}.ix-r{margin:8px 0}.ix-r button{display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%;min-height:44px;margin-top:6px;padding:6px 10px;font:inherit;font-size:13px;text-align:left;border:1.5px solid var(--p);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.ix-r small{display:block}.ix-r button>b{white-space:nowrap}.ix small.ix-e{color:#9a6700}html[data-theme=dark] .ix small.ix-e{color:#d4a72c}.ix input,.ix select{display:block;width:100%;box-sizing:border-box;min-height:44px;margin-top:2px;padding:0 8px;font:inherit;font-size:16px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink)}.ix-m{display:block;color:var(--mute);font-size:12px;margin:4px 0 8px}.oc-p{display:flex;flex-direction:column;gap:8px;max-width:640px}.oc-p .oc-l{max-height:45vh;overflow-y:auto;border:1px solid var(--line);border-radius:10px;padding:4px 10px}.oc-p .oc-l label{display:flex;gap:10px;align-items:center;min-height:44px;border-bottom:1px solid var(--line);font-size:14px;cursor:pointer}.oc-p .oc-l label[hidden]{display:none}.oc-p input[type=checkbox],.oc-f input{width:20px;height:20px;accent-color:var(--p);flex:none}.oc-p small{color:var(--mute)}.oc-p input[type=search]{min-height:44px;font:inherit;font-size:16px;padding:0 12px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink)}.oc-bt{display:flex;gap:8px;flex-wrap:wrap}.oc-bt button{min-height:44px;padding:0 14px;font:inherit;font-size:14px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.oc-f{display:flex;gap:8px;align-items:center;min-height:44px;font-size:14px;cursor:pointer}`;document.head.appendChild(css);
const grupo=(t,el)=>{const d=document.createElement('div');d.className='xg';d.innerHTML=`<div class="xgt">${t}</div><div class="xgb"></div>`;d.lastChild.append(el);return d};
function paineis(){
  const pf=$('xp-f'),pc=$('xp-c');
  if(pf&&!$('oc-f')){const l=document.createElement('label');l.className='oc-f';l.innerHTML='<input type="checkbox" id="oc-f"> Só postos mais baratos com outro cartão';($('xfm')?$('xfm').lastElementChild:pf).append(grupo('Outros cartões',l));
    const c=$('oc-f');c.checked=!!S.ocf;c.addEventListener('change',()=>{S.ocf=c.checked;sv();refaz()})}
  if(pc&&!$('oc-l')){const d=document.createElement('div');d.className='oc-p';
    d.innerHTML=`<div>Escolhe os cartões que tens ou podes pedir. O preço principal de cada posto é o mais baixo entre estes e a Electroverse.</div><input type="search" id="oc-q" placeholder="Procurar cartão" aria-label="Procurar cartão"><div class="oc-bt"><button type="button" data-a="p">Repor os recomendados</button><button type="button" data-a="n">Desmarcar todos</button></div><div class="oc-l" id="oc-l"></div><small>Marcados de início: os que qualquer pessoa pode pedir, sem mensalidade. Os outros pedem contrato, ser sócio, mensalidade ou ter um carro da marca. Tarifas da Plan2Charge de ${data()}; as da IONITY são as da app dela («a partir de», ionity.eu, dezembro de 2026). Quando o preço depende da tensão do posto, conto o mais alto.</small>`;
    const g=document.createElement('details');g.className='xsec';g.innerHTML='<summary><span>Os meus cartões</span><em></em></summary><div class="xsb"></div>';g.lastChild.append(d);pc.append(g);lista();
    $('oc-l').addEventListener('change',()=>{const vis=[...$('oc-l').querySelectorAll('input:checked')].map(i=>i.value);S.oc=vis.filter(v=>!v.startsWith('ix:'));S.ixc=vis.filter(v=>v.startsWith('ix:')).map(v=>v.slice(3));sv();conta();refaz()});
    $('oc-q').addEventListener('input',e=>{const q=e.target.value.toLowerCase();$('oc-l').querySelectorAll('label').forEach(l=>l.hidden=!l.textContent.toLowerCase().includes(q))});
    d.querySelector('.oc-bt').addEventListener('click',e=>{const a=e.target.dataset.a;if(!a)return;if(a==='p'){S.oc=null;S.ixc=null}else{S.oc=[];S.ixc=[]}sv();lista();refaz()})}
}
function conta(){const e=$('oc-l').closest('.xsec');if(e)e.querySelector('em').textContent=$('oc-l').querySelectorAll('input:checked').length+' escolhidos'}
function lista(){$('oc-l').innerHTML=IXN.map(([n,t])=>`<label><input type="checkbox" value="ix:${n}" ${usaIx(n)?'checked':''}><span>${n} <small>indexado ao OMIE · ${t}</small></span></label>`).join('')+todos().map((c,i)=>[c,i]).sort((a,b)=>(a[0].r-b[0].r)||a[0].n.localeCompare(b[0].n,'pt')).map(([c])=>`<label><input type="checkbox" value="${esc(id(c))}" ${usa(c)?'checked':''}><span>${esc(c.n)} <small>${esc(c.p)}${c.sub?' · '+eur(c.sub)+'/mês':''}${c.idx?' · preço indexado, muda todos os dias':''}</small></span></label>`).join('');conta()}
Promise.all([fetch('outros.json',{cache:'no-cache'}),lerOmie()]).then(([x])=>x.ok?x.json():null).then(j=>{if(!j||!j.cartoes)return;D=j;D.cartoes=[...IOA,...D.cartoes.filter(c=>c.n.toLowerCase()!=='ionity')];R=new Map(Object.entries(j.postos));paineis();window.EVOC={best,porFicha,linha,cartoesDe,cab,tudo,indexados,maisBarata,precos,fichas,ev,ganho,melhorFicha,D,fixo,fracVazio};BV++;refaz()}).catch(()=>{});
})();
"""


def injetar(site, html, pasta):
    """Grava o outros.js e acrescenta-o a pagina (uma so vez)."""
    open(os.path.join(pasta, "outros.js"), "w", encoding="utf-8").write(JS)
    tag = f'<!--xoc--><script defer src="outros.js?v={hashlib.sha1(JS.encode()).hexdigest()[:8]}"></script><!--/xoc-->'
    s = re.sub(r"<!--xoc-->.*?<!--/xoc-->\n?", "", html, flags=re.S)
    i = s.rfind("</body>"); i = len(s) if i < 0 else i
    s = s[:i] + tag + "\n" + s[i:]
    if s != html: open(site, "w", encoding="utf-8").write(s)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--site", default=os.path.join("cf", "site", "index.html"))
    ap.add_argument("--recalcular", action="store_true", help="volta a cruzar os postos mesmo que ja tenha sido feito hoje (depois da recolha de precos)")
    a = ap.parse_args()
    pasta = os.path.dirname(os.path.abspath(a.site))
    fj, hoje = os.path.join(pasta, "outros.json"), time.strftime("%Y-%m-%d")
    html = open(a.site, encoding="utf-8").read()
    try:
        gravar_omie(pasta)
    except Exception as e:
        print(f"::warning::Precos OMIE nao atualizados: {e}. Ficam os anteriores.")
    P = ler_pts(html)
    velho = None
    if os.path.exists(fj):
        try: velho = json.load(open(fj, encoding="utf-8"))
        except ValueError: pass
    feito = velho and velho.get("dia") == hoje
    try:
        if feito and not a.recalcular:
            print("Outros cartoes ja atualizados hoje.")
            return injetar(a.site, html, pasta)
        if feito:
            cart = velho["cartoes"]; print("Tabela da Plan2Charge ja lida hoje.")
        else:
            cart = cartoes(); print(f"{len(cart)} tarifas de outros cartoes (sem Electroverse).")
        T = json.loads(baixar(MOBIE + "tariffs.json")); S = json.loads(baixar(MOBIE + "stations.json"))["stations"]
        sets, postos, cont = cruzar(P, S, T)
        if cont["com tarifa"] < .5 * len(P):
            raise RuntimeError(f"so {cont['com tarifa']} de {len(P)} postos com tarifa")
        novo = {"dia": hoje, "cartoes": cart, "sets": sets, "postos": postos}
        open(fj, "w", encoding="utf-8").write(json.dumps(novo, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
        print(f"{len(P)} postos: " + ", ".join(f"{v} {k}" for k, v in cont.items()))
    except Exception as e:
        print(f"::warning::Outros cartoes nao atualizados: {e}. Ficam os dados anteriores.")
        if not velho: return 0
    return injetar(a.site, html, pasta)


if __name__ == "__main__":
    sys.exit(main())
