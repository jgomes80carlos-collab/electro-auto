# Electroverse: atualizacao automatica

O site (https://electro-estado-carregadores.pages.dev/) é atualizado pelo GitHub Actions:

- **De 3 em 3 horas:** só o estado dos carregadores (livre, a carregar, fora de serviço). Demora minutos.
- **Todos os dias, 05:30 UTC:** a recolha completa dos preços de Portugal e Espanha. Demora umas 3 horas.

Em cada atualização, o site fica guardado em `cf/site/index.html` e é publicado no Cloudflare Pages.

- `atualizar_pt_es.py`: recolhe os precos e atualiza o estado.
- `cf/site/index.html`: o mapa.
- `cf/functions/estado.js`: a função que devolve o estado ao vivo.
- `.github/workflows/atualizar.yml`: os agendamentos.

Para correr à mão: "Actions" > "Atualizar carregadores" > "Run workflow", e escolha `rapido` (preços dos favoritos e dos postos abaixo de 0,20 €/kWh, uns 10 minutos), `estado` ou `precos` (recolha completa).

Segredos (Settings > Secrets and variables > Actions): `CLOUDFLARE_API_TOKEN` e `CLOUDFLARE_ACCOUNT_ID`.

## Mudanças e avisos no telemóvel

- No site, a secção **🔔 Mudanças de preço** mostra, por dia, os postos que ficaram mais baratos, mais caros, novos ou que saíram (lê `cf/site/historico.csv`). O link `.../#mudancas` abre-a logo.
- Depois de cada recolha completa de preços, o passo "Aviso no telemovel" envia um resumo para a app **ntfy** (Android/iPhone), também quando nenhum preço mudou, quando a recolha ficou a meio ou quando falhou. Precisa do segredo `NTFY_TOPIC` (o nome do tópico subscrito na app). Opcional: `NTFY_EMAIL` para receber também por email.
- Depois de cada atualização rápida (botão «Preços» em Mais > Preços), chega um aviso com os preços que mudaram, a dizer que nada mudou, ou que falhou (`--avisar-rapido`).
- Datas da última atualização: linha no mapa e quadro em Mais > Preços (função `datas()`), em hora de Portugal.
- Para testar à mão: `NTFY_TOPIC=o-meu-topico python atualizar_pt_es.py --avisar --site cf/site/index.html` (só envia se houver mudanças com a data de hoje).

- **Postos novos, todos os dias às 08:00 (hora de Portugal):** `postos_mobie.py --avisar` (workflow `novos.yml`) compara a lista da MOBI.E e a da Electroverse com os postos já conhecidos (`mobie_vistos.json`) e marca o resumo na ntfy para as 08:00. Corre mais cedo por causa dos atrasos do GitHub. Avisa também quando não há nenhum. O mesmo resumo fica no site, em Mais > Mudanças > Postos novos (`cf/site/novos.json`, últimos 30 dias; o link `.../#novos` abre-o).

## De onde vêm os postos (27/12)

- A lista da **MOBI.E** (`data.mobie.pt`, publicada uma vez por dia, de manhã) é a referência. `postos_mobie.py` liga cada posto dela ao da Electroverse (nome, código, ou operador e distância); os que faltam entram na página a seguir ao `PTS`, entre `<!--xpp-->`, para a recolha de preços não os dar como novos ou saídos.
- Um posto que está nas duas aparece uma vez, com o nome e a chave da Electroverse (favoritos, histórico e registos dependem deles). Os que só a Electroverse tem (Tesla, por exemplo) continuam no mapa.
- Coordenadas: são iguais nas duas em quase todos. Só se corrigem as que a Electroverse põe a mais de 30 km do concelho; nas outras diferenças a MOBI.E também falha.
- **Estado dos postos que só a MOBI.E tem:** vem do ficheiro oficial da MOBI.E para o Ponto de Acesso Nacional (`pgm.mobie.pt/integration/nap/evActualStatus`, acesso livre). O workflow `estado-mobie.yml` lê-o de 30 em 30 minutos e grava só esses postos em `estado.json`, no ramo `estado-mobie` (um único commit, sempre substituído). `/estado` lê-o daí e a ficha mostra a hora da leitura. Nos outros postos o estado continua a ser o da Electroverse, ao vivo.

## Filtros, custo, favoritos e localização (21/12)

- **Potência:** botões AC até 22 kW, DC rápido até 149 kW e DC ultra 150 kW+, vistos conector a conector (com preço máximo, só conta um conector desse tipo abaixo desse preço).
- **Operadores:** lista com caixas de seleção e pesquisa; dá para escolher vários.
- **Custo estimado (⚡):** escolhe o carro e de que % a que % carregas. Usa a curva de carga típica do carro, limitada pela potência de cada ficha, mais perdas, ativação e custo por minuto. No posto aparecem todas as fichas (CCS, Type 2, CHAdeMO…) com o custo de cada uma; escolhe a ficha. "Ordenar: Custo do carregamento" ordena a lista por esse custo.
- **Histórico:** no posto, gráfico do preço mais baixo ao longo dos dias, para todos os postos (lê `precos.json`, com todas as mudanças desde 18/12/2026, e `historico.csv` para os dias anteriores).
- **Mapa:** com o mapa afastado (zoom até 12) os postos juntam-se em bolhas; o anel mostra a proporção de cada cor. No telemóvel, a lista e os filtros sobem num painel.
- **Navegar:** Google Maps ou Waze. O Waze só aceita um destino, por isso numa rota abre a primeira paragem.
- **Atualizar agora (Mais > Preços):** botões para a atualização rápida dos preços e para o estado, com código pessoal. Precisa dos segredos `GH_TOKEN` (chave do GitHub só com Actions: Read and write neste repositório) e `SYNC_CODE` no projeto do Cloudflare Pages (Settings > Variables and Secrets) e da função `cf/functions/atualizar.js`.
- **Site trancado (Cloudflare Access):** com o site trancado, o GitHub só lê os dados guardados no site se tiver os segredos `CF_ACCESS_CLIENT_ID` e `CF_ACCESS_CLIENT_SECRET` (service token com política Service Auth).
- **Navegar aqui:** navegação dentro do site (OSRM, ou Valhalla ao evitar portagens): segue a posição, mostra a próxima viragem e o que falta, e fala em português. Sem trânsito nem radares.
- **Plano B:** com uma rota traçada e a página aberta no ecrã, a tomada de cada paragem é vista de 90 em 90 segundos; se ficar ocupada ou avariar, propõe outra livre.
- **Favoritos e rotas guardadas:** ficam guardados no browser (☆ no posto; ☆ Guardar rota na secção das rotas).
- **Localização:** botão ◎ no mapa; ordena a lista pelos postos mais perto.
- As fichas e os preços por conector só aparecem depois da primeira recolha completa de preços com esta versão do script.

## Planeador, casa, alertas e app (21/12, fase 2)

- **⚙️ Casa e perdas:** preço da eletricidade em casa, potência do carregador de casa e perdas por velocidade de carga (por carro, editáveis). Cada posto mostra quanto pagas a mais ou poupas em relação a carregar em casa.
- **Rotas, "Paragens: Mais barato no total":** escolhe as paragens com o custo total mais baixo (energia, ativação, minutos e o valor do teu tempo em €/h, descontando a energia que sobra à chegada a preço de casa). Mostra o custo de cada paragem.
- **⭐ Alertas dos favoritos:** escolhe um limite por favorito e copia o `alertas.csv` para a raiz do repositório. Depois da recolha diária chega um aviso ntfy quando um favorito desce abaixo do limite, sobe acima dele ou sobe muito (25 % ou mais). Na atualização do estado (de 3 em 3 horas) chega um aviso quando um favorito fica fora de serviço ou volta a funcionar.
- **⚠️ Avisos no mapa:** postos fora de serviço e preços fora do normal (50 % acima do habitual do operador, ou 25 % de subida desde a recolha anterior).
- **📲 App:** o script escreve `manifest.webmanifest`, `sw.js` e os ícones ao lado do `index.html`; o site pode ser instalado no telemóvel e abre sem rede com a última versão (favoritos incluídos).

## Ao vivo, registo, modo carro e dados no site (21/12, fase 3)

- **Ao vivo por ficha:** no posto, "Agora" mostra cada ficha (CCS 120 kW: 1 livre, 1 a carregar…). Precisa da nova `cf/functions/estado.js`.
- **⏰ Quando costuma estar livre / melhor hora:** a atualização do estado (de 3 em 3 horas) junta uma leitura por posto em `cf/site/ocupacao.json` (dias úteis e fim de semana, janelas de 3 horas). O posto mostra a tabela e a melhor janela. O preço é recolhido uma vez por dia e não muda com a hora.
- **📒 Os meus carregamentos:** botão 🔌 Registar carregamento em cada posto (já preenchido com a estimativa) e registo de carregamentos em casa. Resumo por mês: kWh, pago, média €/kWh e poupança face à mesma energia em casa. Exportar/importar CSV.
- **Ficha:** escolhe-se no topo do posto e vale para as três comparações (custo na Electroverse, outros cartões e indexados).
- **Indexados:** na ficha de cada posto, custo da carga com a Ynerluz, a LUZiGÁS e a MEO Energia (indexadas ao OMIE): tarifa do posto (MOBI.E) + OMIE das horas da carga + redes. Escolhe-se a hora de início; o fim sai da ficha e da duração. Tarifas, margens e taxas em `outros_cartoes.py` (YN, LZ, MEO, TAR); a TAR muda todos os anos. Preços OMIE em `cf/site/omie.json`.
- **🚗 Modo carro:** todos os postos até 10, 25 ou 50 km que servem no carro e não estão avariados, por preço da carga ou por distância. Os filtros do mapa não contam. Os 3 primeiros em grande, os outros em linhas (tocar abre), estado ao vivo e navegação. Mantém o ecrã ligado.
- **☁️ Guardar no site:** favoritos, alertas, carregamentos, rotas e definições ficam no Cloudflare (KV), ligados a um código pessoal; o mesmo código no PC e no telemóvel dá os mesmos dados. Precisa de um KV namespace ligado ao projeto Pages com o nome `DADOS` (Settings > Bindings) e da função `cf/functions/dados.js`. Com o segredo `SYNC_CODE` (o mesmo código) no GitHub, os avisos usam esses favoritos e limites e o `alertas.csv` deixa de ser preciso.
- **Logótipos dos operadores:** `cf/site/logos/*.webp`, os que a Electroverse mostra (campo `operator.logoDark`), aparados e reduzidos. O mapa nome → ficheiro é `LOGO` em `atualizar_pt_es.py`. Operador sem logótipo: iniciais numa cor própria.
