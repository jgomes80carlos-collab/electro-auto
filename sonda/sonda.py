import sys,io,contextlib;sys.path.insert(0,'.')
import verificar_ceme as v,json
b=io.StringIO()
with contextlib.redirect_stdout(b):
    E={};a=v.verificar(E,'2026-12-27');print('AVISOS',a);print(json.dumps({k:E.get(k) for k in('lidas','falhas','sinalizados')},ensure_ascii=False));print(len(E.get('dgeg') or []))
    t=v.ler('https://teslaligado.pt/superchargers-portugal.html')
    for k,x in v.ler_tesla(t).items():print(k,x)
    t=v.ler(v.TC.SITE['meo']);print(t[:3300])
open('sonda/res.txt','w').write(b.getvalue())
