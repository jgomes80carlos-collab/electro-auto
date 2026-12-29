// Função (Cloudflare Pages): estado ao vivo dos carregadores da Electroverse.
// Uso: /.netlify/functions/estado?p=lat,lon;lat,lon  (até 12 postos)
// Para cada ponto procura o posto mais próximo (até 60 m) no mapa da Electroverse
// e devolve {lat,lon,pk,ext,estado,evses:{AVAILABLE:2,...},fichas:[{f:'CCS',kw:120,st:'AVAILABLE'}]} ou {lat,lon,erro}.
// Um ponto "lat,lon,m" é de um posto que a Electroverse não tem: o estado vem da MOBI.E (workflow estado-mobie.yml),
// com a hora da leitura em asof. Com mais de 3 horas não serve.
const BASE = 'https://electroverse.com';
const H = {
  'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
  'Accept': '*/*', 'Accept-Language': 'pt-PT,pt;q=0.9,en;q=0.8', 'Origin': BASE, 'Referer': BASE + '/map',
  'Sec-Fetch-Dest': 'empty', 'Sec-Fetch-Mode': 'cors', 'Sec-Fetch-Site': 'same-origin',
};
// ---- MVT (vector tile) mínimo ----
function vint(b, p) { let r = 0, s = 0, x; do { x = b[p++]; r += (x & 0x7f) * 2 ** s; s += 7; } while (x & 0x80); return [r, p]; }
function* fields(b, a, e) {
  let p = a;
  while (p < e) {
    let t; [t, p] = vint(b, p); const f = Math.floor(t / 8), w = t & 7;
    if (w === 0) { let v; [v, p] = vint(b, p); yield [f, w, v]; }
    else if (w === 2) { let l; [l, p] = vint(b, p); yield [f, w, [p, p + l]]; p += l; }
    else if (w === 1) { yield [f, w, new DataView(b.buffer, b.byteOffset + p, 8).getFloat64(0, true)]; p += 8; }
    else if (w === 5) { yield [f, w, new DataView(b.buffer, b.byteOffset + p, 4).getFloat32(0, true)]; p += 4; }
    else throw new Error('wire ' + w);
  }
}
const td = new TextDecoder(), str = (b, r) => td.decode(b.subarray(r[0], r[1])), zz = v => (v % 2 ? -(v + 1) / 2 : v / 2);
export function decodeMVT(b) {
  const layers = {};
  for (const [f, , v] of fields(b, 0, b.length)) {
    if (f !== 3) continue;
    let name = '', keys = [], vals = [], feats = [], ext = 4096;
    for (const [f2, , v2] of fields(b, v[0], v[1])) {
      if (f2 === 1) name = str(b, v2);
      else if (f2 === 3) keys.push(str(b, v2));
      else if (f2 === 4) { let val = null; for (const [f3, , v3] of fields(b, v2[0], v2[1])) val = f3 === 1 ? str(b, v3) : f3 === 6 ? zz(v3) : f3 === 7 ? !!v3 : v3; vals.push(val); }
      else if (f2 === 5) ext = v2;
      else if (f2 === 2) {
        let tags = [], geom = [];
        for (const [f3, , v3] of fields(b, v2[0], v2[1])) if (f3 === 2 || f3 === 4) { const a = []; let p = v3[0]; while (p < v3[1]) { let x; [x, p] = vint(b, p); a.push(x); } if (f3 === 2) tags = a; else geom = a; }
        feats.push([tags, geom]);
      }
    }
    layers[name] = feats.map(([t, g]) => { const pr = {}; for (let i = 0; i < t.length; i += 2) pr[keys[t[i]]] = vals[t[i + 1]]; return [pr, g.length >= 3 ? zz(g[1]) / ext : 0, g.length >= 3 ? zz(g[2]) / ext : 0]; });
  }
  return layers;
}
const Z = 15;
function tileXY(lat, lon, z) { const n = 2 ** z, r = lat * Math.PI / 180; return [(lon + 180) / 360 * n, (1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * n]; }
function toLL(x, y, z) { const n = 2 ** z; return [Math.atan(Math.sinh(Math.PI * (1 - 2 * y / n))) * 180 / Math.PI, x / n * 360 - 180]; }
const dist = (a, b, c, d) => Math.hypot((a - c) * 111320, (b - d) * 111320 * Math.cos(a * Math.PI / 180));
const espera = ms => new Promise(r => setTimeout(r, ms));
// a Electroverse recusa às vezes um pedido (erro HTTP ou resposta vazia): volta a tentar, com pausa, até à hora limite
async function insiste(f, fim, pausas = [300, 800, 1600]) {
  for (let k = 0; ; k++) {
    try { return await f(); } catch (e) { if (k >= pausas.length || Date.now() + pausas[k] > fim) throw e; await espera(pausas[k]); }
  }
}
async function tile(fx, x, y, cache, fim) {
  const k = x + '/' + y; if (!cache[k]) cache[k] = insiste(async () => {
    const r = await fx(`${BASE}/api/proxy/rest/locations/tiles/elastic/${Z}/${x}/${y}?currency=EUR`, { headers: H, signal: AbortSignal.timeout(6000) });
    if (!r.ok) throw new Error('tile HTTP ' + r.status);
    return (decodeMVT(new Uint8Array(await r.arrayBuffer())).hits || []).map(([p, u, v]) => { const [la, lo] = toLL(x + u, y + v, Z); return { pk: String(p._id), st: p.current_status, la, lo }; });
  }, fim);
  return cache[k];
}
const Q = 'query s($pk: String!){chargingLocation(pk:$pk){externalId evses{edges{node{status connectors{edges{node{kilowatts standard{name}}}}}}}}}';
const STD = { IEC_62196_T2_COMBO: 'CCS', IEC_62196_T2: 'T2', CHADEMO: 'CHAdeMO', IEC_62196_T1: 'T1', IEC_62196_T1_COMBO: 'CCS1', TESLA_S: 'Tesla', TESLA_R: 'Tesla', DOMESTIC_F: 'Schuko' };
const pedeTomadas = (fx, pk, fim, pausas) => insiste(async () => {
  const x = await fx(`${BASE}/api/proxy/graphql`, { method: 'POST', headers: { ...H, 'content-type': 'application/json' }, signal: AbortSignal.timeout(6000), body: JSON.stringify({ operationName: 's', query: Q, variables: { pk } }) });
  if (!x.ok) throw new Error('graphql HTTP ' + x.status);
  const L = (await x.json())?.data?.chargingLocation; if (!L?.evses?.edges) throw new Error('resposta vazia');
  return L;
}, fim, pausas);
function tomadas(r, L) {
  if (L.externalId) r.ext = L.externalId;   // para abrir o posto na app
  r.evses = {}; r.fichas = [];
  for (const e of L.evses.edges) {
    const s = e.node.status === 'INOPERATIVE' ? 'OUTOFORDER' : e.node.status || 'UNKNOWN'; r.evses[s] = (r.evses[s] || 0) + 1;
    for (const c of (e.node.connectors?.edges || [])) { const n = c.node || {}, sd = n.standard?.name || ''; r.fichas.push({ f: STD[sd] || sd, kw: n.kilowatts || null, st: s }); }
  }
}
// kv (opcional): lembra o número (pk) do posto em cada coordenada, que não muda; assim basta um pedido por posto, e não dois
export async function lookup(pts, fx = fetch, kv = null) {
  const cache = {}, fim = Date.now() + 12000, ck = (lat, lon) => 'pk:' + lat.toFixed(6) + ',' + lon.toFixed(6);
  const found = pts.map(([lat, lon]) => ({ lat, lon }));
  const falta = [];
  for (const r of found) {   // um de cada vez: o site recusa muitos pedidos em paralelo
    const pk = kv && await kv.get(ck(r.lat, r.lon)).catch(() => null);
    if (pk) try { tomadas(r, await pedeTomadas(fx, pk, fim, [400])); r.pk = pk; continue; } catch (e) { /* procura-o no mapa */ }
    falta.push(r);
  }
  await Promise.all(falta.map(async r => {
    const { lat, lon } = r;
    try {
      const [tx, ty] = tileXY(lat, lon, Z), xs = new Set([Math.floor(tx)]), ys = new Set([Math.floor(ty)]);
      const fxp = tx % 1, fyp = ty % 1; if (fxp < .02) xs.add(Math.floor(tx) - 1); if (fxp > .98) xs.add(Math.floor(tx) + 1); if (fyp < .02) ys.add(Math.floor(ty) - 1); if (fyp > .98) ys.add(Math.floor(ty) + 1);
      let best = null, bd = 60;
      for (const x of xs) for (const y of ys) for (const h of await tile(fx, x, y, cache, fim)) { const d = dist(lat, lon, h.la, h.lo); if (d < bd) { bd = d; best = h; } }
      if (best) { r.pk = best.pk; r.estado = best.st; r.m = Math.round(bd); } else r.erro = 'nao encontrado';
    } catch (e) { r.erro = String(e.message || e); }
  }));
  for (const r of falta) {
    if (!r.pk) continue;
    try { tomadas(r, await pedeTomadas(fx, r.pk, fim)); if (kv) await kv.put(ck(r.lat, r.lon), r.pk).catch(() => {}); } catch (e) { /* fica só o estado do mapa, que também é de agora */ }
  }
  return found;
}
const MOBIE = 'https://raw.githubusercontent.com/jgomes80carlos-collab/electro-auto/estado-mobie/estado.json';
export async function mobie(pts, fx = fetch) {
  let J = null;
  try { const r = await fx(MOBIE, { cf: { cacheTtl: 120 } }); if (r.ok) J = await r.json(); } catch (e) { /* sem estado */ }
  const velho = !J || Date.now() - Date.parse(J.asof) > 3 * 36e5;
  return pts.map(([lat, lon]) => {
    const p = velho ? null : J.postos[lat.toFixed(5) + ',' + lon.toFixed(5)];
    return p ? { lat, lon, asof: J.asof, ...p } : { lat, lon, erro: 'sem estado da MOBI.E' };
  });
}
const CORS = { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Methods': 'GET, OPTIONS', 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'public, max-age=60' };
export async function onRequest(context) {
  const req = context.request;
  if (req.method === 'OPTIONS') return new Response('', { headers: CORS });
  const p = new URL(req.url).searchParams.get('p') || '';
  const pts = p.split(';').map(s => { const [a, b, m] = s.split(','); return [Number(a || NaN), Number(b || NaN), m === 'm']; }).filter(a => Number.isFinite(a[0]) && Number.isFinite(a[1]) && Math.abs(a[0]) <= 90 && Math.abs(a[1]) <= 180).slice(0, 12);
  if (!pts.length) return new Response(JSON.stringify({ erro: 'use ?p=lat,lon;lat,lon' }), { status: 400, headers: CORS });
  const E = pts.filter(a => !a[2]), M = pts.filter(a => a[2]);
  const [e, m] = await Promise.all([E.length ? lookup(E, fetch, context.env && context.env.DADOS) : [], M.length ? mobie(M) : []]);
  // uma resposta incompleta não pode ficar guardada: senão, tentar outra vez dava o mesmo erro durante um minuto
  const bom = [...e, ...m].every(r => r.evses);
  return new Response(JSON.stringify(pts.map(a => (a[2] ? m : e).shift())), { headers: bom ? CORS : { ...CORS, 'Cache-Control': 'no-store' } });
}
