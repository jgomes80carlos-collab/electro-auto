import sys,re;sys.path.insert(0,'.')
import tarifas_ceme as t,verificar_ceme as v
U=sorted({x['url'] for x in t.CEME}|{x['url'] for x in t._fixos('2026-12-27') if x['url']})+["https://factorenergia.pt/servicos/cartao-mobilidade-eletrica/","https://www.dgeg.gov.pt/pt/areas-setoriais/energia/energia-eletrica/mobilidade-eletrica/operacao-e-comercializacao/regime-transitorio/ceme-registados/","https://www.factorenergia.pt/wp-content/uploads/2026/12/Tabela_precos_VECard_2027.pdf","https://www.galp.com/pt/pt/particulares/estrada/cartao-galpelectric-info","https://pt.moeveglobal.com/pt/utilizacao/produtos-servicos/carregamento-eletrico"]
with open('sonda/res.txt','w') as f:
  for u in U:
    try: x=v.ler(u)
    except Exception as e: f.write(f'=== {u}\nERRO {type(e).__name__} {e}\n');continue
    f.write(f'=== {u}\nok {len(x)}\n')
    if 'dgeg' in u: f.write(x[:9000]+'\n');continue
    fim=0
    for m in re.finditer(r'\b[01][.,]\s?\d{2,4}\b',x):
      if m.start()<fim:continue
      f.write('  > '+x[max(0,m.start()-110):m.end()+110]+'\n');fim=m.end()+110
