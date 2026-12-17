# Electroverse: atualizacao automatica

Todos os dias, o GitHub Actions recolhe os precos de Portugal e Espanha, atualiza o mapa e publica no Cloudflare Pages (https://electro-estado-carregadores.pages.dev/).

- `atualizar_pt_es.py`: recolhe os precos e atualiza `cf/site/index.html`.
- `cf/site/index.html`: o mapa.
- `cf/functions/estado.js`: a funcao que devolve o estado ao vivo.
- `.github/workflows/atualizar.yml`: o agendamento. Pode correr a mao em "Actions" > "Atualizar carregadores" > "Run workflow".

Segredos necessarios (Settings > Secrets and variables > Actions): `CLOUDFLARE_API_TOKEN` e `CLOUDFLARE_ACCOUNT_ID`.
