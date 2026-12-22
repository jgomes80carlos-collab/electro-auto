// Função (Cloudflare Pages): lança no GitHub a atualização rápida dos preços ou a do estado, a pedido do site.
// Variáveis secretas do projeto no Cloudflare: GH_TOKEN (chave do GitHub, só com Actions deste repositório) e SYNC_CODE (código pessoal).
// GET  /atualizar -> {pronto, corrida}             (última corrida; não precisa de código)
// POST /atualizar com cabeçalho X-Codigo e corpo {"modo":"rapido"|"estado"} -> {ok:true}
const REPO = 'jgomes80carlos-collab/electro-auto', FLUXO = 'atualizar.yml', ESPERA = 5 * 60e3;
const H = { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' };
const out = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: H });
const gh = (env, caminho, init = {}) => fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${FLUXO}/${caminho}`, {
  ...init, headers: { Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'electro-estado', 'Content-Type': 'application/json', Authorization: `Bearer ${env.GH_TOKEN}` } });
const resumo = r => ({ id: r.id, ativa: r.status !== 'completed', bem: r.conclusion === 'success', modo: (/\((\w+)\)/.exec(r.display_title || '') || [])[1] || '', inicio: r.run_started_at, fim: r.updated_at });
async function corridas(env) {
  const r = await gh(env, 'runs?per_page=5');
  if (!r.ok) throw new Error(r.status === 401 ? 'A chave do GitHub não é válida ou acabou o prazo.' : `O GitHub respondeu ${r.status}.`);
  return ((await r.json()).workflow_runs || []).map(resumo);
}
async function igual(a, b) {
  const h = async t => new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(t)));
  const [x, y] = [await h(a), await h(b)]; let d = 0;
  for (let i = 0; i < x.length; i++) d |= x[i] ^ y[i];
  return d === 0;
}
export async function onRequest({ request, env }) {
  const codigo = (env.SYNC_CODE || '').trim();
  if (!env.GH_TOKEN || codigo.length < 8) return out({ pronto: false, erro: 'Falta ligar os botões ao GitHub (GH_TOKEN e SYNC_CODE no Cloudflare).' }, request.method === 'GET' ? 200 : 503);
  try {
    if (request.method === 'GET') { const c = await corridas(env); return out({ pronto: true, corrida: c.find(x => x.ativa) || c[0] || null }); }
    if (request.method !== 'POST') return out({ erro: 'Método não suportado.' }, 405);
    if (!await igual((request.headers.get('X-Codigo') || '').trim(), codigo)) {
      await new Promise(f => setTimeout(f, 1500));
      return out({ erro: 'O código não está certo.' }, 401);
    }
    const { modo } = await request.json().catch(() => ({}));
    if (modo !== 'rapido' && modo !== 'estado') return out({ erro: 'Pedido inválido.' }, 400);
    const c = await corridas(env), ativa = c.find(x => x.ativa);
    if (ativa) return out({ erro: 'Já há uma atualização a correr.', corrida: ativa }, 409);
    const ult = c.find(x => x.bem && (x.modo === modo || x.modo === 'rapido'));
    if (ult && Date.now() - Date.parse(ult.fim) < ESPERA) return out({ erro: 'A última acabou há menos de 5 minutos.', corrida: ult }, 429);
    const r = await gh(env, 'dispatches', { method: 'POST', body: JSON.stringify({ ref: 'main', inputs: { modo } }) });
    if (!r.ok) return out({ erro: r.status === 403 || r.status === 404 ? 'A chave do GitHub não tem permissão para lançar atualizações.' : `O GitHub respondeu ${r.status}.` }, 502);
    return out({ ok: true });
  } catch (e) { return out({ erro: e.message || 'Sem resposta do GitHub.' }, 502); }
}
