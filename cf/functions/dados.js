// Função (Cloudflare Pages): guarda os dados pessoais do site (favoritos, alertas, carregamentos, rotas, definições)
// num KV ligado ao projeto com o nome DADOS, separados por um código pessoal (só se guarda o hash do código).
// GET  /dados  com cabeçalho X-Codigo  -> {ts, dados} ou {} se ainda não houver nada
// PUT  /dados  com cabeçalho X-Codigo e corpo JSON {ts, dados} -> {ok:true, ts}
const H = { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' };
const out = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: H });
async function chave(codigo) {
  const d = await crypto.subtle.digest('SHA-256', new TextEncoder().encode('electro:' + codigo));
  return 'u:' + [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, '0')).join('');
}
export async function onRequest({ request, env }) {
  if (!env.DADOS) return out({ erro: 'Falta ligar o KV "DADOS" ao projeto no Cloudflare (Settings > Bindings).' }, 503);
  const codigo = (request.headers.get('X-Codigo') || '').trim();
  if (codigo.length < 8 || codigo.length > 200) return out({ erro: 'Código pessoal inválido (mínimo 8 caracteres).' }, 400);
  const k = await chave(codigo);
  if (request.method === 'GET') {
    const v = await env.DADOS.get(k);
    return new Response(v || '{}', { headers: H });
  }
  if (request.method === 'PUT' || request.method === 'POST') {
    const txt = await request.text();
    if (txt.length > 2_000_000) return out({ erro: 'Dados demasiado grandes.' }, 413);
    let j; try { j = JSON.parse(txt); } catch (e) { return out({ erro: 'JSON inválido.' }, 400); }
    if (!j || typeof j !== 'object' || typeof j.ts !== 'number' || typeof j.dados !== 'object') return out({ erro: 'Formato inválido.' }, 400);
    await env.DADOS.put(k, JSON.stringify({ ts: j.ts, dados: j.dados }));
    return out({ ok: true, ts: j.ts });
  }
  return out({ erro: 'Método não suportado.' }, 405);
}
