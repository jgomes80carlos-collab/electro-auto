#!/usr/bin/env bash
# Grava no repositorio os precos acabados de recolher (modos precos e rapido): guardar_precos.sh "mensagem"
set -e
git config user.name "atualizacao-automatica"
git config user.email "actions@users.noreply.github.com"
# A recolha demora horas e o repositorio pode mudar entretanto. Para nunca perder os precos: guarda os
# ficheiros gerados, passa para o repositorio atual e volta a po-los por cima.
ANTES=$(git rev-parse HEAD)
mkdir -p "$RUNNER_TEMP/novo"
for f in index.html historico.csv precos.json outros.json outros.js omie.json; do [ -e "cf/site/$f" ] && cp "cf/site/$f" "$RUNNER_TEMP/novo/"; done
for n in 1 2 3; do
  git fetch origin main
  git reset --hard origin/main
  cp "$RUNNER_TEMP"/novo/* cf/site/
  # se o codigo do site mudou durante a recolha, volta a montar a pagina com o codigo novo
  if [ "$(git rev-parse HEAD)" != "$ANTES" ]; then
    python atualizar_pt_es.py --so-estado --site cf/site/index.html || cp "$RUNNER_TEMP/novo/index.html" cf/site/index.html
    python outros_cartoes.py --site cf/site/index.html || true
  fi
  git add cf/site/index.html cf/site/historico.csv
  git add cf/site/precos.json || true
  git add cf/site/outros.json cf/site/outros.js || true
  git add cf/site/omie.json || true
  git commit -m "$1" || echo "Sem alteracoes"
  git push origin HEAD:main && exit 0
done
exit 1
