# Electroverse: atualizacao automatica

O site (https://electro-estado-carregadores.pages.dev/) é atualizado pelo GitHub Actions:

- **De 3 em 3 horas:** só o estado dos carregadores (livre, a carregar, fora de serviço). Demora minutos.
- **Todos os dias, 05:30 UTC:** a recolha completa dos preços de Portugal e Espanha. Demora umas 3 horas.

Em cada atualização, o site fica guardado em `cf/site/index.html` e é publicado no Cloudflare Pages.

- `atualizar_pt_es.py`: recolhe os precos e atualiza o estado.
- `cf/site/index.html`: o mapa.
- `cf/functions/estado.js`: a função que devolve o estado ao vivo.
- `.github/workflows/atualizar.yml`: os agendamentos.

Para correr à mão: "Actions" > "Atualizar carregadores" > "Run workflow", e escolha `estado` ou `precos`.

Segredos (Settings > Secrets and variables > Actions): `CLOUDFLARE_API_TOKEN` e `CLOUDFLARE_ACCOUNT_ID`.

## Mudanças e avisos no telemóvel

- No site, a secção **🔔 Mudanças de preço** mostra, por dia, os postos que ficaram mais baratos, mais caros, novos ou que saíram (lê `cf/site/historico.csv`). O link `.../#mudancas` abre-a logo.
- Depois de cada recolha completa de preços, o passo "Aviso no telemovel" envia um resumo para a app **ntfy** (Android/iPhone). Precisa do segredo `NTFY_TOPIC` (o nome do tópico subscrito na app). Opcional: `NTFY_EMAIL` para receber também por email.
- Para testar à mão: `NTFY_TOPIC=o-meu-topico python atualizar_pt_es.py --avisar --site cf/site/index.html` (só envia se houver mudanças com a data de hoje).

## Filtros, custo, favoritos e localização (21/12)

- **Potência:** botões AC até 22 kW, DC rápido até 149 kW e DC ultra 150 kW+, vistos conector a conector (com preço máximo, só conta um conector desse tipo abaixo desse preço).
- **Operadores:** lista com caixas de seleção e pesquisa; dá para escolher vários.
- **Custo estimado (⚡):** escolhe o carro e de que % a que % carregas. Usa a curva de carga típica do carro, limitada pela potência de cada ficha, mais perdas, ativação e custo por minuto. No posto aparecem todas as fichas (CCS, Type 2, CHAdeMO…) com o custo de cada uma; escolhe a ficha. "Ordenar: Custo do carregamento" ordena a lista por esse custo.
- **Histórico:** no posto, gráfico do preço mais baixo ao longo dos dias (lê `historico.csv`).
- **Favoritos e rotas guardadas:** ficam guardados no browser (☆ no posto; ☆ Guardar rota na secção das rotas).
- **Localização:** botão ◎ no mapa; ordena a lista pelos postos mais perto.
- As fichas e os preços por conector só aparecem depois da primeira recolha completa de preços com esta versão do script.
