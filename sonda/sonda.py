import sys,re,ssl,subprocess,urllib.request;sys.path.insert(0,'.')
import verificar_ceme as v
f=open('sonda/res.txt','w')
def ctx(h):
    pem=ssl.get_server_certificate((h,443));x=subprocess.run(['openssl','x509','-noout','-text'],input=pem,capture_output=True,text=True).stdout
    u=re.search(r'CA Issuers - URI:(\S+)',x).group(1);c=ssl.create_default_context();c.verify_flags&=~0x80000
    b=urllib.request.urlopen(u,timeout=20).read();c.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(b) if b[:1]==b'\x30' else b.decode());return c
try:
    import html as H
    for u in('https://www.enable-mobility.com/robots.txt','https://www.enable-mobility.com/precos-de-carregamento'):
        b=urllib.request.urlopen(urllib.request.Request(u,headers={'User-Agent':v.UA}),timeout=40,context=ctx('www.enable-mobility.com')).read().decode()
        t=re.sub(r'\s+',' ',H.unescape(re.sub(r'<[^>]+>',' ',re.sub(r'<(script|style)\b.*?</\1>',' ',b,flags=re.S))));f.write('ENABLE '+t[:6500]+'\n')
except Exception as e:f.write('ENABLE ERRO '+repr(e)+'\n')
for u,a in(('https://www.edp.pt/particulares/servicos/mobilidade-eletrica/carregar-fora-de-casa/','kWh'),('https://www.meoenergia.pt/mobilidade-eletrica','kWh')):
    t=v.ler(u);f.write('=== '+u+'\n'+'\n'.join('> '+t[max(0,m.start()-400):m.end()+400] for m in list(re.finditer(a,t))[:4])+'\n')
