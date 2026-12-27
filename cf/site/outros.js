/* Outros cartoes: compara a Electroverse com outros cartoes em cada posto. Gerado por outros_cartoes.py. */
(()=>{
const X=window.EVX;if(!X||!X.obd||!X.pop||!X.opOk)return;
const {S,sv,XV,curva}=X.obd,$=s=>document.getElementById(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=v=>v.toLocaleString('pt-PT',{minimumFractionDigits:2,maximumFractionDigits:2})+' €';
const IVA=[1.23,1.22,1.16],MIN=0.05; // continente, Madeira, Açores; diferença mínima para contar
let D=null,R=new Map(),CC=new Map(),CT='';
const chave=r=>r[0]+'|'+(+r[12]).toFixed(5)+'|'+(+r[13]).toFixed(5);
const id=c=>c.n+'|'+c.p,AH={n:'Sem cartão',p:'pagamento no posto',ah:1,r:0};
const lzi=c=>c.idx&&/^luzig/i.test(c.n); // a LUZiGÁS indexada tem a sua comparação (Indexados)
const todos=()=>[AH,...D.cartoes.filter(c=>!lzi(c))];
const usa=c=>Array.isArray(S.oc)?S.oc.includes(id(c)):!c.r;

// ---- mesma simulação da app: carro, perdas e conector
const carro=()=>XV[S.car]?S.car:(XV[($('rcar')||{}).value]?$('rcar').value:'ford');
const subs=()=>{try{return JSON.parse(localStorage.getItem('ev-f2')||'{}').sub||{}}catch(e){return {}}};
const desc=(r,s)=>r[4]==='Powerdot'&&s.pd?.25:r[4]==='IONITY'&&s.io?.4:0;
function fichas(r,s){const d=1-desc(r,s),p0=r[7]==null?null:r[7]*d,px=r[8]!=null?r[8]*d:p0;
  if(Array.isArray(r[17])&&r[17].length)return r[17].map(c=>({f:c[0]||'?',kw:+c[1]||0,p:c[2]==null?null:c[2]*d,fee:+c[3]||0,mn:+c[4]||0}));
  const pc=[...new Set(String(r[6]||'').split(';').map(Number).filter(v=>v>0))].sort((a,b)=>b-a),mx=+r[5]||0,L=[],k=(kw,p)=>({f:kw>22?'DC':'AC',kw,p,fee:+r[9]||0,mn:+r[10]||0});
  pc.forEach(kw=>L.push(k(kw,p0)));
  if(mx&&!pc.includes(mx))L.unshift(k(mx,pc.length?px:p0));
  if(!L.length)L.push(k(0,p0));
  if(mx>22&&!L.some(c=>c.f==='AC'))L.push(k(22,px));
  return L}
const eDC=c=>['CCS','CHAdeMO','CCS1','DC'].includes(c.f)||(c.f!=='T2'&&c.f!=='AC'&&c.kw>22);
const serve=(c,V)=>!V.pl||c.f==='AC'||c.f==='DC'||V.pl.includes(c.f);
function carga(ck,dc,kw){const V=XV[ck],l=S.loss[ck],a=Math.max(0,Math.min(99,S.sa)),b=Math.max(a+1,Math.min(100,S.sb));let h=0,E=0;
  for(let s=a;s<b;s++){const q=Math.min(1,b-s),e=V.kwh*q/100,pw=Math.max(1,Math.min(dc?curva(V.dc,s+q/2):V.ac,kw||(dc?50:11))),
    i=e*(1+(dc?(pw<=50?l[3]:l[4]):(pw<=3.7?l[0]:pw<=11?l[1]:l[2]))/100);h+=i/pw;E+=i}return {E,h}}
const CG=new Map();
const cargaC=(dc,kw)=>{const k=dc+'|'+kw;let v=CG.get(k);if(!v)CG.set(k,v=carga(carro(),dc,kw));return v};

// ---- horas de vazio (hora de Portugal continental)
const lx=new Intl.DateTimeFormat('en-GB',{timeZone:'Europe/Lisbon',weekday:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
const verao=d=>{const p=new Intl.DateTimeFormat('en-GB',{timeZone:'Europe/Lisbon',timeZoneName:'longOffset'}).formatToParts(d).find(x=>x.type==='timeZoneName').value;return /\+01/.test(p)};
function vazio(c,dia,m,ver){ // m = minutos desde a meia-noite
  if(c==='d')return m<480||m>=1320;
  if(c!=='s')return false;
  if(dia==='Sun')return true;
  if(dia==='Sat')return ver?m<540||(m>=840&&m<1200)||m>=1320:m<570||(m>=780&&m<1110)||m>=1320;
  return m<420}
let INI=null; // hora de início escolhida (ms); null = agora
const ini=()=>INI!=null&&INI>Date.now()-9e5?INI:Date.now();
const FV=new Map();
function fracVazio(c,h,ti=Date.now()){if(!c)return 0;const n=Math.max(1,Math.min(288,Math.ceil(h*12))),t0=Math.floor(ti/3e5),k=c+n+'|'+t0;if(FV.has(k))return FV.get(k);
  let v=0;const ver=verao(new Date(ti));for(let i=0;i<n;i++){const p={};lx.formatToParts(new Date(t0*3e5+(i+.5)*h*36e5/n)).forEach(x=>p[x.type]=x.value);if(vazio(c,p.weekday,+p.hour*60+ +p.minute,ver))v++}
  FV.set(k,v/n);return v/n}

// ---- custo com cada cartão
const parte=(a,b,m)=>Math.max(0,Math.min(m,b==null?Infinity:b)-a); // minutos do escalão que a carga apanha
function operador(comps,pl,E,m){let t=0,ha=false,en=false;for(const [p,u,v,a,b] of comps){if(p!==pl)continue;ha=true;
  if(u==='c')t+=v;else if(u==='m')t+=v*parte(a,b,m);else{en=true;t+=v*E*parte(a,b,m)/m}}return ha?{t,en}:null}
function hora(h,ini,dur,ti){ // fração do tempo [ini, ini+dur] (min) dentro do horário
  if(!h)return 1;const q=s=>+s.slice(0,2)*60+ +s.slice(3,5),a=q(h[0]),b=q(h[1]),p={};lx.formatToParts(new Date(ti)).forEach(x=>p[x.type]=x.value);
  const t0=+p.hour*60+ +p.minute+ini;let n=0;for(let i=0;i<20;i++){const t=(t0+(i+.5)*dur/20)%1440;if(a<=b?t>=a&&t<=b:t>=a||t<=b)n++}return n/20}
function fixo(c,op,dc,kw,E,m,ti=Date.now()){const L=c.f.filter(k=>(!k.op||k.op.includes(op))&&(!k.pt||k.pt===(dc?'DC':'AC'))&&(k.k0==null||kw>=k.k0)&&(k.k1==null||kw<=k.k1));
  const so=t=>{const a=L.filter(k=>k.t===t),b=a.filter(k=>k.op);return b.length?b:a};
  const en=so('E');if(!en.length)return null;let t=en[0].v*E;const f=so('F');if(f.length)t+=f[0].v;
  so('T').forEach(k=>{const a=(k.d0||0)/60,d=parte(a,k.d1!=null?k.d1/60:null,m);if(d>0)t+=k.v*d*hora(k.h,a,d,ti)});return t}
// tarifa do operador (OPC) nesta ficha, sem IVA; várias tomadas do mesmo tipo com tarifas diferentes: conta a mais cara
function opc(fs,c,pl,E,m){const nomes=c.f==='DC'?['CCS','CHAdeMO']:c.f==='AC'?['T2']:[c.f==='CCS1'?'CCS':c.f],tf=nomes.map(n=>fs[n]).find(v=>v&&v.length)||[];
  let w=null;for(const i of tf){const o=operador(D.sets[i],pl,E,m);if(!o)return null;if(w==null||o.t>w)w=o.t}return w}
function precos(r,c,ti=Date.now()){ // [{c,t}] por ordem de preço, para a ficha c
  const x=R.get(chave(r));if(!x)return [];const [op,rede,reg,fs]=x,dc=eDC(c),{E,h}=cargaC(dc,c.kw),m=h*60,iv=IVA[reg],pior=pl=>opc(fs,c,pl,E,m);
  const reg_=pior('r'),ah=pior('a'),out=[];
  for(const k of todos()){if(!usa(k))continue;let t=null;
    if(k.ah)t=ah==null?null:ah*iv;
    else if(k.f)t=k.n==='GoldEnergy'&&!rede?null:fixo(k,op,dc,c.kw,E,m,ti);
    else if(rede&&reg_!=null&&!(k.ac&&dc)){const v=fracVazio(k.c,h,ti);t=(reg_+E*(k.e[0]*(1-v)+k.e[1]*v+k.iec)+k.at)*iv}
    if(t!=null&&isFinite(t))out.push({c:k,t})}
  return out.sort((a,b)=>a.t-b.t)}
const ev=(r,c)=>{if(c.p==null||r[14]===0)return null;const {E,h}=cargaC(eDC(c),c.kw);return E*c.p+c.fee+c.mn*h*60};
function melhorFicha(r,s){const V=XV[carro()];let b=null,j0=-1;fichas(r,s).forEach((c,j)=>{if(!serve(c,V))return;const t=ev(r,c),h=cargaC(eDC(c),c.kw).h;if(t!=null&&(!b||t<b.t-1e-9||(Math.abs(t-b.t)<1e-9&&h<b.h))){b={c,t,h};j0=j}
  });if(!b){const L=fichas(r,s),j=L.findIndex(c=>serve(c,V));if(j>=0){b={c:L[j],t:null};j0=j}}return b?{...b,j:j0}:null}
const assina=()=>[carro(),S.sa,S.sb,JSON.stringify(S.loss),JSON.stringify(S.oc||0),JSON.stringify(subs()),Math.floor(Date.now()/3e5)].join('|');
function ganho(r){const a=assina();if(a!==CT){CT=a;CC=new Map();CG.clear();FV.clear()}
  if(CC.has(r))return CC.get(r);const b=melhorFicha(r,subs());let g=null;if(b&&b.t!=null){const p=precos(r,b.c)[0];if(p)g=b.t-p.t}CC.set(r,g);return g}

// ---- indexados ao OMIE: Ynerluz e LUZiGÁS (€/kWh sem IVA)
// Ynerluz (pré-pago, ciclo diário): (1+perdas médias) × (OMIE médio do dia no período + 0,02) + 0,025 + redes
// LUZiGÁS (ciclo semanal): (OMIE médio das horas em que o carro está ligado + margem e custos do sistema) × (1+perdas) + redes
let O=null,OT=0;
const Q=9e5,IEC=.001,YN={k:.02,ceme:.025,b:.1531,m:.0713,at:.1572};
const LZ={f:['Como na fatura de fev/2026',.04],c:['Só cartão (K 0,05)',.0683],k:['Só cartão (K 0,01)',.0283],h:['Luz de casa e cartão',.0233]};
const TAR={2026:{b:[.1192,.0266],m:[.0812,.0157],eg:.1088},2027:{b:[.0897,.0252],m:[.0576,.0149],eg:.052}}; // ERSE: [fora de vazio, vazio] e taxa EGME
const tar=d=>TAR[d.slice(0,4)]||TAR[2027];
const ld=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/Lisbon',year:'numeric',month:'2-digit',day:'2-digit'}),QM=new Map();
function qi(q){let v=QM.get(q);if(!v){const t=new Date(q*Q),p={};lx.formatToParts(t).forEach(x=>p[x.type]=x.value);const m=+p.hour*60+ +p.minute;
  QM.set(q,v={d:ld.format(t),v:+vazio('d',p.weekday,m),s:+vazio('s',p.weekday,m,verao(t))})}return v}
// preço de um quarto de hora; se ainda não saiu, vale o da mesma hora do último dia publicado (e fica marcado como estimativa)
function om(q){for(let k=0;k<4;k++){const v=O.p[q-O.q0-96*k];if(v!=null)return {v:v/1000,e:k>0}}return null}
const perda=(n,q)=>{const v=O[n][q-O.q0];return v??(n==='b'?YN.b:YN.m)};
function mediasDia(){const s={};O.p.forEach((v,i)=>{if(v==null)return;const x=qi(O.q0+i),k=x.d+x.v;(s[k]=s[k]||[0,0])[0]+=v/1000;s[k][1]++});O.md=s}
function medDia(q){for(let k=0;k<4;k++){const x=qi(q-96*k),a=O.md[x.d+x.v];if(a&&a[1]>=(x.v?32:50))return {v:a[0]/a[1],e:k>0}}return null}
const FT=new Map();
function fatias(dc,kw){const ck=carro(),k=[ck,dc,kw,S.sa,S.sb,JSON.stringify(S.loss)].join('|');if(FT.has(k))return FT.get(k); // [hora do meio, kWh] em bocados de 5 min, com a curva do carro
  const V=XV[ck],l=S.loss[ck],a=Math.max(0,Math.min(99,S.sa)),b=Math.max(a+1,Math.min(100,S.sb)),L=[];let h=0;
  for(let s=a;s<b;s++){const q=Math.min(1,b-s),pw=Math.max(1,Math.min(dc?curva(V.dc,s+q/2):V.ac,kw||(dc?50:11))),i=V.kwh*q/100*(1+(dc?(pw<=50?l[3]:l[4]):(pw<=3.7?l[0]:pw<=11?l[1]:l[2]))/100),d=i/pw,n=Math.ceil(d*12);
    for(let j=0;j<n;j++)L.push([h+(j+.5)*d/n,i/n]);h+=d}
  FT.set(k,L);return L}
function indexados(r,c,ti){ // [{n,t,mt,op,en,at,e}] com IVA: t = baixa tensão, mt = média tensão
  const x=R.get(chave(r));if(!O||!x||!x[1])return null;const dc=eDC(c),{E,h}=cargaC(dc,c.kw),iv=IVA[x[2]],op=opc(x[3],c,'r',E,h*60);if(op==null)return null;
  const F=fatias(dc,c.kw).map(([a,e])=>[Math.floor((ti+a*36e5)/Q),e]),mg=(LZ[S.lzg]||LZ.f)[1],eg=tar(ld.format(new Date(ti))).eg;
  const conta=n=>{let y=0,ye=false,o=0,p=0,k=0,l=0,le=false;
    for(const [q,e] of F){const a=medDia(q),i=qi(q),T=tar(i.d)[n];if(!a)return null;ye=ye||a.e;y+=e*((1+YN[n])*(a.v+YN.k)+YN.ceme+T[i.v]+IEC)}
    for(let q=Math.floor(ti/36e5)*4,z=Math.floor((ti+h*36e5-1)/36e5)*4+4;q<z;q++){const a=om(q);if(!a)return null;le=le||a.e;o+=a.v;p+=perda(n,q);k++}
    for(const [q,e] of F){const i=qi(q);l+=e*((o/k+mg)*(1+p/k)+tar(i.d)[n][i.s]+IEC)}
    return {y,l,ye,le}};
  const b=conta('b'),m=conta('m');if(!b||!m)return null;
  const f=(n,en,em,at,e)=>({n,t:(op+en+at)*iv,mt:(op+em+at)*iv,op:op*iv,en:en*iv,at:at*iv,e,kw:en*iv/E});
  return [f('Ynerluz',b.y,m.y,YN.at,b.ye),f('LUZiGÁS',b.l,m.l,eg,b.le)].sort((a,b)=>a.t-b.t)}
const hm=t=>new Date(t).toLocaleTimeString('pt-PT',{timeZone:'Europe/Lisbon',hour:'2-digit',minute:'2-digit'});
function quando(t){const a=ld.format(new Date()),d=ld.format(new Date(t)),n=Math.round((Date.parse(d)-Date.parse(a))/864e5);return (n===0?'às ':n===1?'amanhã às ':n===-1?'ontem às ':d.slice(8)+'/'+d.slice(5,7)+' às ')+hm(t)}
const fimOmie=()=>(O.q0+O.p.length)*Q;
function maisBarata(r,c){const h=cargaC(eDC(c),c.kw).h*36e5;let b=null; // melhor início entre agora e o fim dos preços publicados
  for(let t=Date.now();t+h<=fimOmie();t=(Math.floor(t/18e5)+1)*18e5){const v=indexados(r,c,t);if(v&&(!b||v[0].t<b.v-.005))b={t,v:v[0].t}}return b}
const dur=h=>{const m=Math.round(h*60);return m<60?m+' min':Math.floor(m/60)+' h'+(m%60?' '+m%60+' min':'')};
function corpoIx(r,sel){const s=subs(),L=fichas(r,s),b=melhorFicha(r,s),j=sel??(b?b.j:-1),c=L[j];if(!c||!O)return '';
  const ti=ini(),V=indexados(r,c,ti);if(!V)return '';
  const h=cargaC(eDC(c),c.kw).h,te=ev(r,c),p=t=>String(t).padStart(2,'0'),d=ld.format(new Date(ti)),mg=LZ[S.lzg]?S.lzg:'f';
  return `<b>Indexados ao OMIE</b> <small>${esc(c.f)} ${c.kw?c.kw+' kW':''}, ${S.sa}→${S.sb} %</small>`+
    `<div class="ix-h"><label>Início<input type="datetime-local" class="ix-i" value="${d}T${hm(ti)}"></label><div>Fim <b>${quando(ti+h*36e5).replace(/^às /,'')}</b> · ${dur(h)} a carregar</div></div>`+
    `<div class="oc-bt"><button type="button" data-ix="a">Agora</button><button type="button" data-ix="b">Hora mais barata</button></div>`+
    '<ol>'+V.map(k=>{const df=te==null?null:te-k.t;return `<li><span>${k.n} <small>posto ${eur(k.op)} + energia ${eur(k.en)} + ativação ${eur(k.at)}</small>${k.e?'<small class="ix-e">Estimativa: o OMIE dessas horas ainda não saiu</small>':''}</span><b>${eur(k.t)}${df==null||Math.abs(df)<.005?'':`<small class="${df>0?'oc-b':'oc-c'}">${df>0?'−':'+'}${eur(Math.abs(df))}</small>`}</b></li>`}).join('')+'</ol>'+
    `<label class="ix-m">O meu contrato LUZiGÁS<select class="ix-s">${Object.entries(LZ).map(([k,v])=>`<option value="${k}" ${k===mg?'selected':''}>${v[0]}</option>`).join('')}</select></label>`+
    `<div class="oc-n">${te==null?'':'Electroverse: '+eur(te)+'. '}Com IVA e redes, contando baixa tensão. Se o posto for de média tensão: ${V.map(k=>k.n+' '+eur(k.mt)).join(', ')}. Preços OMIE publicados até ${quando(fimOmie()).replace(/^às /,'hoje às ')}; os do dia seguinte saem ao início da tarde. Fontes: tarifa do posto da <a href="https://data.mobie.pt/" target="_blank" rel="noopener">MOBI.E</a>, OMIE por <a href="https://dados.tiagofelicia.pt/" target="_blank" rel="noopener">Tiago Felícia</a> (CC BY 4.0).</div>`}
const melhorIx=(r,sel)=>{const s=subs(),b=melhorFicha(r,s),c=fichas(r,s)[sel??(b?b.j:-1)],v=c&&indexados(r,c,ini());return v?v[0].n+' '+eur(v[0].t):''};
const lerOmie=()=>fetch('omie.json',{cache:'no-cache'}).then(x=>x.ok?x.json():null).then(j=>{if(!j||!j.p||!j.p.length)return;O=j;OT=Date.now();mediasDia()}).catch(()=>{});
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'&&Date.now()-OT>36e5)lerOmie()});

// ---- no posto
const data=()=>D.dia.split('-').reverse().slice(0,2).join('/');
function corpo(r,sel){if(assina()!==CT)ganho(r);const s=subs(),L=fichas(r,s),b=melhorFicha(r,s),j=sel??(b?b.j:-1),c=L[j];if(!c)return '';
  const x=R.get(chave(r)),te=ev(r,c),ps=precos(r,c,ini());
  const nome=`<b>💳 Outros cartões</b> <small>${esc(c.f)} ${c.kw?c.kw+' kW':''}, ${INI!=null&&ini()===INI?'se começares '+quando(INI):'se carregares agora'}</small>`;
  if(!ps.length)return nome+`<div class="oc-n">${!x?'Este posto não aparece nos dados da MOBI.E.':'Sem preços de outros cartões para esta ficha.'}</div>`;
  const p=ps[0],df=te==null?null:te-p.t;
  let h=nome+(df==null?'':df>=MIN?`<div class="oc-m oc-v">Mais barato com ${esc(p.c.n)}: poupas ${eur(df)} face à Electroverse${p.c.q?' (se o posto aceitar este cartão)':''}</div>`:df<=-MIN?`<div class="oc-m">✅ A Electroverse é a mais barata: ${eur(-df)} menos do que a melhor alternativa</div>`:`<div class="oc-m">Custa praticamente o mesmo que a Electroverse</div>`);
  h+='<ol>'+ps.slice(0,3).map(k=>{const d=te==null?null:te-k.t;return `<li><span>${esc(k.c.n)} <small>${esc(k.c.p)}${k.c.sub?', '+eur(k.c.sub)+'/mês não incluídos':''}${k.c.q?' · ⚠️ confirma na app se aceita este posto':''}</small></span><b>${eur(k.t)}${d==null||Math.abs(d)<.005?'':`<small class="${d>0?'oc-b':'oc-c'}">${d>0?'−':'+'}${eur(Math.abs(d))}</small>`}</b></li>`}).join('')+'</ol>';
  h+=`<div class="oc-n">${te==null?'':'Electroverse: '+eur(te)+'. '}Estimativa com IVA, para a carga acima. Comparei ${ps.length} ${ps.length===1?'opção':'opções'} de "Os meus cartões" (Mais › Preços). Fontes: <a href="https://plan2charge.app/" target="_blank" rel="noopener">Plan2Charge</a>, <a href="https://data.mobie.pt/" target="_blank" rel="noopener">MOBI.E</a>, ${data()}.</div>`;
  return h}
const VI=new Map(),pop0=X.pop;
X.pop=r=>{const h=pop0(r);if(!D)return h;try{const k=chave(r);VI.set(k,r);const b=corpo(r),x=corpoIx(r);if(!b)return h;const t=`<div class="oc" data-k="${esc(k)}">${b}</div>`+(x?`<div class="oc ix" data-k="${esc(k)}" data-r="${esc(melhorIx(r))}">${x}</div>`:''),i=h.indexOf('<div class="xocw"');return i<0?h+t:h.slice(0,i)+t+h.slice(i)}catch(e){console.warn('outros cartões',e);return h}};
// volta a fazer as contas das duas comparações com a ficha e a hora escolhidas
function refazPop(p){const f=p.querySelector('.xc input:checked'),v=f?+f.value:undefined;
  p.querySelectorAll('.oc').forEach(o=>{const r=VI.get(o.dataset.k);if(!r)return;const ix=o.classList.contains('ix');o.innerHTML=ix?corpoIx(r,v)||'<div class="oc-n">Sem preço indexado para esta ficha.</div>':corpo(r,v);
    const em=o.closest('.xsec')&&o.closest('.xsec').querySelector('summary em');if(em){if(ix)em.textContent=melhorIx(r,v);else em.textContent=o.querySelector('.oc-m.oc-v')?'há mais barato':''}})}
// hora de parede em Portugal (AAAA-MM-DDTHH:MM) para ms
function lisboa(s){const u=Date.parse(s+':00Z');return isNaN(u)?null:verao(new Date(u))?u-36e5:u}
document.addEventListener('change',e=>{const i=e.target,p=i&&i.closest&&i.closest('.xp');if(!p)return;
  if(i.type==='radio'&&i.closest('.xc'))refazPop(p);
  else if(i.classList.contains('ix-i')){INI=lisboa(i.value);refazPop(p)}
  else if(i.classList.contains('ix-s')){S.lzg=i.value;sv();refazPop(p)}},true);
document.addEventListener('click',e=>{const t=e.target.closest&&e.target.closest('[data-ix]'),p=t&&t.closest('.xp');if(!p)return;
  if(t.dataset.ix==='a')INI=null;else{const r=VI.get(t.closest('.ix').dataset.k),f=p.querySelector('.xc input:checked'),s=subs(),b=melhorFicha(r,s),c=fichas(r,s)[f?+f.value:b?b.j:0],m=c&&maisBarata(r,c);
    if(!m){t.textContent='Os preços publicados não chegam';return}INI=m.t}
  refazPop(p)});

// ---- filtro e "Os meus cartões"
const ok0=X.opOk;X.opOk=r=>ok0(r)&&(!S.ocf||!D||(ganho(r)||0)>=MIN);
const refaz=()=>{const e=$('na');if(e)e.dispatchEvent(new Event('change'))};
const css=document.createElement('style');css.textContent=`.oc{margin:0 0 8px;padding:8px;border:1px solid var(--line);border-radius:10px;background:var(--card);font-size:13px}.oc small{color:var(--mute);font-weight:400}.oc ol{list-style:none;margin:6px 0;padding:0}.oc li{display:flex;gap:8px;justify-content:space-between;padding:5px 0;border-top:1px solid var(--line)}.oc li span{min-width:0;overflow-wrap:anywhere}.oc li b{flex:none;text-align:right;white-space:nowrap}.oc li b small{display:block}.oc small.oc-b,.oc .oc-v{color:#1a7f37}.oc small.oc-c{color:#cf222e}html[data-theme=dark] .oc small.oc-b,html[data-theme=dark] .oc .oc-v{color:#4ac26b}html[data-theme=dark] .oc small.oc-c{color:#ff7b72}.oc-m{font-weight:700;margin-top:4px}.oc-n{color:var(--mute);font-size:12px}.ix-h{margin:8px 0;color:var(--mute);font-size:12px}.ix-h div{margin-top:6px}.ix-h b{color:var(--ink);font-size:16px}.ix li small{display:block}.ix small.ix-e{color:#9a6700}html[data-theme=dark] .ix small.ix-e{color:#d4a72c}.ix input,.ix select{display:block;width:100%;box-sizing:border-box;min-height:44px;margin-top:2px;padding:0 8px;font:inherit;font-size:16px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink)}.ix-m{display:block;color:var(--mute);font-size:12px;margin:4px 0 8px}.oc-p{display:flex;flex-direction:column;gap:8px;max-width:640px}.oc-p .oc-l{max-height:45vh;overflow-y:auto;border:1px solid var(--line);border-radius:10px;padding:4px 10px}.oc-p .oc-l label{display:flex;gap:10px;align-items:center;min-height:44px;border-bottom:1px solid var(--line);font-size:14px;cursor:pointer}.oc-p .oc-l label[hidden]{display:none}.oc-p input[type=checkbox],.oc-f input{width:20px;height:20px;accent-color:var(--p);flex:none}.oc-p small{color:var(--mute)}.oc-p input[type=search]{min-height:44px;font:inherit;font-size:16px;padding:0 12px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink)}.oc-bt{display:flex;gap:8px;flex-wrap:wrap}.oc-bt button{min-height:44px;padding:0 14px;font:inherit;font-size:14px;border:1.5px solid var(--bd);border-radius:10px;background:var(--bg);color:var(--ink);cursor:pointer}.oc-f{display:flex;gap:8px;align-items:center;min-height:44px;font-size:14px;cursor:pointer}`;document.head.appendChild(css);
const grupo=(t,el)=>{const d=document.createElement('div');d.className='xg';d.innerHTML=`<div class="xgt">${t}</div><div class="xgb"></div>`;d.lastChild.append(el);return d};
function paineis(){
  const pf=$('xp-f'),pc=$('xp-c');
  if(pf&&!$('oc-f')){const l=document.createElement('label');l.className='oc-f';l.innerHTML='<input type="checkbox" id="oc-f"> Só postos mais baratos com outro cartão';($('xfm')?$('xfm').lastElementChild:pf).append(grupo('Outros cartões',l));
    const c=$('oc-f');c.checked=!!S.ocf;c.addEventListener('change',()=>{S.ocf=c.checked;sv();refaz()})}
  if(pc&&!$('oc-l')){const d=document.createElement('div');d.className='oc-p';
    d.innerHTML=`<div>Escolhe os cartões que tens ou podes pedir. Em cada posto comparo-os com a Electroverse.</div><input type="search" id="oc-q" placeholder="Procurar cartão" aria-label="Procurar cartão"><div class="oc-bt"><button type="button" data-a="p">Repor os recomendados</button><button type="button" data-a="n">Desmarcar todos</button></div><div class="oc-l" id="oc-l"></div><small>Marcados de início: os que qualquer pessoa pode pedir, sem mensalidade. Os outros pedem contrato, ser sócio, mensalidade ou ter um carro da marca. Tarifas da Plan2Charge de ${data()}. Quando o preço depende da tensão do posto, conto o mais alto.</small>`;
    const g=document.createElement('details');g.className='xsec';g.innerHTML='<summary><span>Os meus cartões</span><em></em></summary><div class="xsb"></div>';g.lastChild.append(d);pc.append(g);lista();
    $('oc-l').addEventListener('change',()=>{const vis=[...$('oc-l').querySelectorAll('input')];S.oc=vis.filter(i=>i.checked).map(i=>i.value);sv();conta();if(S.ocf)refaz()});
    $('oc-q').addEventListener('input',e=>{const q=e.target.value.toLowerCase();$('oc-l').querySelectorAll('label').forEach(l=>l.hidden=!l.textContent.toLowerCase().includes(q))});
    d.querySelector('.oc-bt').addEventListener('click',e=>{const a=e.target.dataset.a;if(!a)return;if(a==='p')delete S.oc;else S.oc=[];sv();lista();if(S.ocf)refaz()})}
}
function conta(){const e=$('oc-l').closest('.xsec');if(e)e.querySelector('em').textContent=$('oc-l').querySelectorAll('input:checked').length+' escolhidos'}
function lista(){$('oc-l').innerHTML=todos().map((c,i)=>[c,i]).sort((a,b)=>(a[0].r-b[0].r)||a[0].n.localeCompare(b[0].n,'pt')).map(([c])=>`<label><input type="checkbox" value="${esc(id(c))}" ${usa(c)?'checked':''}><span>${esc(c.n)} <small>${esc(c.p)}${c.sub?' · '+eur(c.sub)+'/mês':''}${c.idx?' · preço indexado, muda todos os dias':''}</small></span></label>`).join('');conta()}
Promise.all([fetch('outros.json',{cache:'no-cache'}),lerOmie()]).then(([x])=>x.ok?x.json():null).then(j=>{if(!j||!j.cartoes)return;D=j;R=new Map(Object.entries(j.postos));paineis();if(S.ocf)refaz();window.EVOC={indexados,maisBarata,precos,fichas,ev,ganho,melhorFicha,D,fixo,fracVazio}}).catch(()=>{});
})();
