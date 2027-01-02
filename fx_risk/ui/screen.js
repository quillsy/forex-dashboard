"use strict";
const D=localModel, C=D.ccy, fx=fxAnalysis(D);
const $=id=>document.getElementById(id);
const state={tab:"overview",base:"EUR",quote:"USD",basket:false,other:"GBP",n:60,mixWindow:60,comp:"GBPUSD",
  modeMap:'detail',ranking:'a',level:95,amount:10000,byUnit:{},block:5,steps:20,mix:50,phaseIndex:59};
const tabs=[["overview","Überblick"],["compare","Korrelation"],["vol","Volatilität"],["phase","Marktphasen"],["loss","Verlustrisiko"],["mc","Monte Carlo"],["mix","Risikomix"]];
const periods=[15,30,60,90];
if(Object.keys(D.corr).join(",")!==periods.join(","))throw Error("Korrelationsfenster");
const mixWindows=[20,60,120,252];
const labels=["Ruhig","Im Mittelfeld","Erhöht"];
const cache=new Map();
// Small changes and amounts remain distinguishable from a measured zero.
const tiny=new Intl.NumberFormat("de-DE",{maximumSignificantDigits:2});
function f(x,n=2){
  if(!Number.isFinite(x))throw Error("Zahl fehlt");
  if(!cache.has(n))cache.set(n,new Intl.NumberFormat("de-DE",{minimumFractionDigits:n,maximumFractionDigits:n}));
  if(n>0 && x!==0 && Math.abs(x)<.5*Math.pow(10,-n))return tiny.format(x).replace("-","−");
  return cache.get(n).format(x===0?0:x).replace("-","−");
}
const pct=(x,n=2)=>f(x,n)+" %";
const sign=(x,n=2)=>(x>0 && (n>0 || x>=.5)?"+":"")+f(x,n);
const delta=(x,n=2)=>sign(x,n)+" %";
const label=t=>t.length===3?t+" vs. Korb":t.slice(0,3)+"/"+t.slice(3);
const short=d=>d.slice(8,10)+"."+d.slice(5,7)+".";
const day=d=>short(d)+d.slice(0,4);
const current=()=>state.base+(state.basket?"":state.quote);
const other=()=>state.other+(state.basket?"":state.quote);
const dir=(t)=>t.length===3?"Index relativ zu sieben Währungen":"Recheneinheit "+t.slice(3);
const s=state;
function btn(info,field,value,active,cl=""){
  return `<button type="button" class="${cl}" data-field="${field}" data-val="${value}" aria-pressed="${active}">${info}</button>`;
}
function group(name,k,options,v=s[k]){
  return `<div class="group" role="group" aria-label="${name}">${options.map(a=>{
    let [id,l]=Array.isArray(a)?a:[a,a];
    return btn(l,k,id,id===v);
  }).join("")}</div>`;
}
function select(name,k,options,v=s[k],cl=""){
  return `<select class="${cl}" aria-label="${name}" data-select="${k}">${options.map(a=>{
    let [id,l]=Array.isArray(a)?a:[a,a];
    return `<option value="${id}"${id===v?" selected":""}>${l}</option>`;
  }).join("")}</select>`;
}
function head(title,subtitle="",actions=""){
  return `<div class="head"><div><h2>${title}</h2>${subtitle?`<p class="sub">${subtitle}</p>`:""}</div>${actions}</div>`;
}
function note(text,attention=false){return `<aside class="note${attention?" attn":""}">${text}</aside>`}
function more(title,text){return `<details><summary>${title}</summary>${text}</details>`}
function tiles(rows){
  return `<dl class="metrics">${rows.map(([t,v,a,color="",id=""])=>`<div class="metric"><dt>${t}</dt><dd><span class="number ${color}">${v}</span><span class="small"${id?` id="${id}"`:""}>${a}</span></dd></div>`).join("")}</dl>`;
}
function pairs(rows){return `<dl class="list">${rows.map(([k,v])=>`<div><dt>${k}</dt><dd>${v}</dd></div>`).join("")}</dl>`}
function table(headers,rows,highlight=-1){
  return `<div class="wrap-table"><table class="data"><thead><tr>${headers.map(t=>`<th scope="col">${t}</th>`).join("")}</tr></thead><tbody>${rows.map(row=>`<tr>${row.map((v,i)=>`<td${i===highlight?' class="em"':""}>${v}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}
const instruments=()=>Object.keys(D.loss).filter(t=>t.length===6);
const alternative=(...args)=>C.find(c=>!args.includes(c));
const periodsControl=()=>`<div class="row compact"><span class="small">Tage</span>${group("Korrelation in Tagen","n",periods)}</div>`;
function prepareComparison(reset=false){
  if(!C.includes(s.other) || s.other===s.base || (!s.basket && s.other===s.quote))s.other=alternative(s.base,s.quote);
  if(reset||s.comp.length!==current().length || fx.canonical(current())===fx.canonical(s.comp))s.comp=other();
}
function renderFilters(){
  const viewMode=()=>group("Instrument","mode",[["pair","Paare"],["currency","Währungen"]],s.basket?"currency":"pair");
  const mapMode=()=>group("Darstellung","modeMap",[["detail","Zwei vergleichen"],["map",s.basket?"8 × 8":"28 × 28"]]);
  if(s.tab==="vol" || (s.tab==="compare" && s.modeMap==="map")){
    $("filter").innerHTML=`${viewMode()}${s.tab==="compare"?mapMode():'<span class="small">Stand '+day(D.last)+' · EZB-Referenzen</span>'}`;
    return;
  }
  const mix=s.tab==="mix";
  const single=s.basket&&!mix;
  const selector=`<div class="row compact">${select("Basiswährung","base",C,s.base,"quote")}
    ${single?`<strong>gegen 7er-Korb</strong>`:`<button class="swap" type="button" aria-label="Währungspaar umkehren" data-action="flip">⇄</button>${select("Kurswährung","quote",C.filter(c=>c!==s.base),s.quote,"quote")}`}
    ${mix?`<span class="quiet">und</span>${select("Zweite Basiswährung","other",C.filter(c=>c!==s.base&&c!==s.quote),s.other,"quote")}<span>/ ${s.quote}</span>`:""}</div>`;
  $("filter").innerHTML=
    `<div class="row">${mix?"":group("Instrument","mode",[["pair","Paar"],["currency","Währung"]],s.basket?"currency":"pair")}${selector}${s.tab==="compare"?mapMode():""}</div>
    ${mix?`<div class="row"><span class="small">Risikofenster</span>${group("Schritte für Risikobeiträge","mixWindow",mixWindows)}</div>`:
     s.tab==="compare" ? `<div class="row"><label for="comparison">Vergleich</label>${select("Vergleichsreihe","comp",(single?C:instruments()).filter(t=>fx.canonical(t)!==fx.canonical(current())).map(t=>[t,label(t)])).replace("<select ",'<select id="comparison" ')}</div>`:
     `<span class="small">${single?"Gleich gewichtet · geometrischer Korb":"Eine Einheit "+s.base+" gemessen in "+s.quote}</span>`}`;
}
function selectMatrix(a,b) {
  const basis=s.basket?"":s.quote;
  if(s.base===b)[a,b]=[b,a];
  s.base=a;
  if(s.basket&&s.base===s.quote)s.quote=alternative(s.base,b);
  s.other=b;s.comp=b+basis;
}
function colorCell(x){const k=Math.round(Math.abs(x)*10);return k?(x<0?"d":"c")+k:""}
function matrix(){
  const codes=s.basket?C:C.filter(c=>c!==s.quote), unit=s.basket?"":s.quote;
  return `<div class="heatbox"><table class="heatmap" aria-label="Korrelationen der letzten ${s.n} Referenztage"><thead><tr><th scope="col">ρ</th>${codes.map(c=>`<th scope="col" class="${c===s.base||c===s.other?"hi":""}">${c}</th>`).join("")}</tr></thead>
  <tbody>${codes.map(a=>`<tr><th scope="row" class="${a===s.base||a===s.other?"hi":""}">${a}</th>${codes.map(b=>{
    if(a===b)return '<td><span class="cell diag" aria-label="Dieselbe Reihe">1</span></td>';
    let k=fx.corr(a+unit,b+unit,s.n),selected=(s.base===a&&s.other===b)||(s.base===b&&s.other===a);
    return `<td><button class="cell ${colorCell(k)}" type="button" data-cell="${a}${b}" aria-pressed="${selected}" aria-label="${label(a+unit)} mit ${label(b+unit)}, ${f(k,3)}">${f(k)}</button></td>`;
  }).join("")}</tr>`).join("")}</tbody></table></div>
  <div class="scale"><span>−1</span><span class="ramp"></span><span>+1</span></div>`;
}


function gauge(position){
 const x=Math.max(2,Math.min(298,position*3));
 return `<svg class="gauge" viewBox="0 0 300 26" preserveAspectRatio="none" aria-hidden="true">
 <rect x="0" y="9" width="59" height="8" rx="3" fill="var(--bs)"/>
 <rect x="62" y="9" width="176" height="8" rx="3" fill="var(--ae)"/>
 <rect x="241" y="9" width="59" height="8" rx="3" fill="var(--as)"/>
 <rect x="${x-2}" y="4" width="4" height="18" rx="2" fill="var(--ink)"/></svg>`;
}
function chartMarkup(description){
  return `<figure class="stack"><div id="chart" class="chart" role="img" aria-label="${description}" tabindex="0"></div><figcaption class="chart-readout" id="reading"></figcaption></figure>`;
}
function lineChart(obj,mc=false){
  const host=$("chart"), reading=$("reading");
  if(!host||!reading)return;
  const w=Math.floor(host.getBoundingClientRect().width);
  if(w<80)return;
  const compact=w<460, h=mc?(compact?246:274):(compact?199:w>700?232:205);
  const x0=compact?43:48,x1=w-11,y0=15,y1=h-30, series=mc?obj:[obj.a,obj.b];
  const count=series[0].length, last=count-1;
  let min=Math.min(...series.flat()),max=Math.max(...series.flat());
  if(!mc){min=Math.min(min,obj.bands[0]);max=Math.max(max,obj.bands[2])}
  let raw=(max-min)/4,scale=10**Math.floor(Math.log10(Math.max(.0001,raw)));
  let step=([1,1.5,2,2.5,3,4,5,6,8,10].find(v=>v*scale>=raw)||10)*scale;
  const lo=mc?Math.floor(min/step)*step:Math.max(0,Math.floor(min/step)*step),hi=Math.ceil(max/step)*step;
  const X=i=>x0+(x1-x0)*i/last, Y=v=>y1-(y1-y0)*(v-lo)/(hi-lo||1);
  const p=(a,i)=>X(i).toFixed(2)+","+Y(a[i]).toFixed(2);
  const pts=a=>a.map((v,i)=>p(a,i)),line=a=>pts(a).join(" ");
  const band=(a,b)=>pts(a).concat(pts(b).reverse()).join(" ");
  let ticks="";
  const dp=step<1||Math.abs(step-Math.round(step))>.01?1:0;
  for(let i=0;i<12&&lo+step*i<hi+.0000001;i++){
    const v=lo+i*step, y=Y(v);
    ticks+=`<line x1="${x0}" x2="${x1}" y1="${y}" y2="${y}" class="${Math.abs(v)<.00001?"zero":"grid"}"/><text x="${x0-7}" y="${y+4}" text-anchor="end">${f(Math.abs(v)<.00001?0:v,dp)}%</text>`;
  }
  let xticks=mc?(s.steps===5?[0,1,2,3,4,5]:[0,.25,.5,.75,1].map(k=>Math.round(last*k))):
    (compact?[0,.333,.667,1]:[0,.2,.4,.6,.8,1]).map(k=>Math.round(last*k));
  ticks+=xticks.map((v,i)=>`<text x="${X(v)}" y="${h-6}" text-anchor="${i===0?"start":v===last?"end":"middle"}">${mc?v===0?"Start":v:short(D.dates[v])}</text>`).join("");
  const fill=mc?`<polygon points="${band(obj[0],obj[4])}" class="envelope"/><polygon points="${band(obj[1],obj[3])}" class="envelope-deep"/>`:
    `<rect x="${x0}" y="${Y(obj.bands[2])}" width="${x1-x0}" height="${Y(obj.bands[0])-Y(obj.bands[2])}" class="envelope"/>`;
  const curves=mc?`<polyline class="line" points="${line(obj[2])}"/>`:
    `<polyline class="line second" points="${line(obj.b)}"/><polyline class="line" points="${line(obj.a)}"/>`;
  host.innerHTML=`<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">${fill}${ticks}${curves}<g id="cursor"></g></svg>`;
  let index=last;
  function show(i){
    index=Math.max(0,Math.min(last,i));
    const x=X(index);
    const vals=mc?[obj[0][index],obj[2][index],obj[4][index]]:[obj.a[index],obj.b[index]];
    $("cursor").innerHTML=`<line class="cursor" x1="${x}" y1="${y0}" x2="${x}" y2="${y1}"/>`+vals.map((v,j)=>`<circle cx="${x}" cy="${Y(v)}" r="3.5" fill="${j===1?"var(--blue)":"var(--ac)"}" stroke="var(--panel)" stroke-width="1.3"/>`).join("");
    reading.innerHTML=mc?`<strong>Schritt ${index}</strong><span>5 % · ${delta(vals[0])}</span><span>Median · ${delta(vals[1])}</span><span>95 % · ${delta(vals[2])}</span>`:
    `<strong>${day(D.dates[index])}</strong><span class="ac">20 · ${pct(vals[0])}</span><span class="blue">60 · ${pct(vals[1])}</span>`;
  }
  host.onpointermove=e=>show(Math.round(last*(e.clientX-host.getBoundingClientRect().left-x0)/(x1-x0)));
  host.onpointerdown=host.onpointermove;
  host.onpointerleave=e=>{if(e.pointerType==="mouse")show(last)};
  host.onkeydown=e=>{
    const keys={ArrowRight:index+1,ArrowLeft:index-1,Home:0,End:last};
    if(Object.hasOwn(keys,e.key)){e.preventDefault();show(keys[e.key]);host.setAttribute("aria-label",reading.innerText)}
  };
  show(last);
}
function overview(){
  const t=current(),v=D.vol[fx.canonical(t)],r=D.loss[t],u=other(),a=fx.corr(t,u,s.n),b=fx.otherBase(t,u,s.n);
  const below=v.below,ref=s.basket?"Jeweils gegen die sieben übrigen Währungen":"Alle sieben Reihen gegenüber "+s.quote;
  const gaugeText=`${below} von 756 vorherigen Werten lagen auf oder unter diesem Niveau.`;
  return `<div class="section">
  ${tiles([["Volatilität · 20 Schritte",pct(v.a.at(-1)),label(t)+" · annualisiert","ac"],
  ["Schwankungsphase",labels[v.state],"Perzentil "+f(v.percentile,1)+" von 100"],
  ["Historischer VaR · "+s.level+" %",pct(r[s.level][0]),"Verlustschwelle · 1 Schritt"],
  ["Expected Shortfall",pct(r[s.level][1]),"Ø der schwersten "+(s.level===95?"5":"1")+" %"]])}
  <div class="side">
   <section class="panel bigger">
    <div class="stack">${head("Schwankung · "+label(t),"Annualisierte Schwankung · letzte 252 Referenztage")}
     <div class="legend"><span class="key">20 Schritte</span><span class="key second">60 Schritte</span><span class="key band">20er-Band¹</span></div>
    </div>
    ${chartMarkup("Gleitende Volatilität über 20 und 60 Bewegungen. Mit Pfeiltasten Werte erkunden.")}
    <div><div class="statline"><button class="maplink" data-field="tab" data-val="phase">Schwankungsphasen ansehen →</button><span class="tag ${v.state===2?"warm":v.state===1?"normal":""}">${labels[v.state]}</span></div>
     ${gauge(v.percentile)}
     <div class="statline small"><span>Ruhig unter ${pct(v.bands[0])}</span><span>Erhöht über ${pct(v.bands[2])}</span></div>
    </div>
    <div class="stack"><p class="sub">${gaugeText}</p><p class="small">¹ Das Band zeigt für den letzten Stichtag das 20. bis 80. Perzentil der 756 vorherigen 20-Tage-Werte. Frühere Phasen haben eigene Grenzen.</p></div>
   </section>
   <section class="panel vset">
    ${head("Korrelationen",ref,periodsControl())}
    ${matrix()}
    <div class="stack" id="summary"><div class="statline"><div class="row"><strong>${label(t)} und ${label(u)}</strong><strong class="value ac">${f(a)}</strong></div><button class="tag" data-action="deepen">Vergleich vertiefen →</button></div>
     <div class="statline"><p class="small">Gegen einen gemeinsamen ${b.currencies.length}er-Korb · <strong>${f(b.rho)}</strong></p><button class="maplink" data-action="big">${s.basket?"8 × 8":"28 × 28"} öffnen</button></div>
    </div>
   </section>
  </div>
  <div class="panel stack">${more("So liest du diese Zahlen",`<p>Die Korrelation über ${s.n} Tage verwendet ${s.n} gemeinsame Tagesänderungen aus ${s.n+1} EZB-Ständen. Sie misst den Gleichlauf logarithmischer Änderungen, von −1 für exakt gegenläufig bis +1 für exakt gleichgerichtet. Null schließt einen nichtlinearen Zusammenhang nicht aus. Die Diagonale vergleicht jede Reihe mit sich selbst.</p><p>Die Schwankung entspricht der Stichprobenstreuung dieser Änderungen mal √252. Der Zustand beschreibt die beobachtete Schwankung und gibt keine Kursrichtung vor. Der VaR verwendet einfache relative Verluste aus 1.000 Schritten.</p><p>Alle Reihen stammen aus simultanen Euro-Referenzen. Ein Schritt führt zur nächsten EZB-Feststellung, auch über Wochenenden. Einzelwährungen sind relative Indizes gegenüber dem geometrischen Mittel der sieben übrigen Währungen.</p>`)}</div>
  </div>`;
}


function compare(){
  if(s.modeMap==="map")return largeMap();
  const t=current(),u=s.comp,r=fx.corr(t,u,s.n),prev=fx.corr(t,u,s.n,1),k=fx.otherBase(t,u,s.n),d=D.days[s.n];
  const description=k?(k.common?"Die Paare teilen sich "+k.common+".":"Die beiden Währungen haben jeweils einen eigenen Siebenerkorb."):
     "Die Paare haben keine gemeinsame Währung. Ein direkter Austausch einer gemeinsamen Bezugswährung entfällt.";
  const detail=k?`<p>Für die zweite Rechnung werden ${k.currencies.join(", ")} gemeinsam als geometrischer Korb verwendet. ${k.common?"Die gemeinsame Seite "+k.common+" entfällt. Die Richtung der beiden Quotierungen bleibt erhalten.":"Die beiden untersuchten Währungen sind aus dem Korb ausgeschlossen."}</p>`:"";
  let list=(s.basket?C:Object.keys(D.vol).filter(x=>x.length===6))
    .filter(x=>fx.canonical(x)!==fx.canonical(t)).map(x=>[x,fx.corr(t,x,s.n),fx.corr(t,x,s.n,1)])
    .sort((a,b)=>Math.abs(b[1])-Math.abs(a[1]));
  return `<div class="section">
   <div class="panel vset">
    ${head(label(t)+" und "+label(u),"Korrelation täglicher Logänderungen · "+day(d[1])+" bis "+day(d[2]),periodsControl())}
    <div class="kvs"><div><span class="quiet">Letzte ${s.n} Tage</span><strong class="number ac">${f(r,3)}</strong></div>
    <div><span class="quiet">Vorherige ${s.n} Tage</span><strong class="number">${f(prev,3)}</strong></div>
    <div><span class="quiet">${k?"Gegen "+k.currencies.length+"er-Korb":"Veränderung"}</span><strong class="number blue">${k?f(k.rho,3):sign(r-prev,3)}</strong></div></div>
    ${corrLines(t,u,k)}
    ${note(`<p><strong>${description}</strong> Die Korrelation verändert sich gegenüber dem vorigen Abschnitt um ${sign(r-prev,3)}.</p>${detail}${k?'<p>Der Vergleich mit dem Ersatzkorb zeigt den Einfluss der Bezugswahl. Beide Reihen teilen auch diesen Korb. Ein ursächlicher Anteil lässt sich daraus nicht ableiten.</p>':""}`)}
    <div class="small">${s.n} gemeinsame Tagesänderungen aus ${s.n+1} EZB-Ständen. Die Vorperiode reicht vom ${day(d[0])} bis ${day(d[1])}. Nur der Randkurs wird geteilt.</div>
   </div>
   <div class="side equal">
    <div class="panel vset">
      ${head("Gleichlauf je Zeitraum","Dieselben zwei Reihen über vier Fenster")}
      ${table(["Tage","Zuletzt","Davor",...(k?["Korb","Korb davor"]:["Δ"])],periods.map(n=>[f(n,0),f(fx.corr(t,u,n),3),f(fx.corr(t,u,n,1),3),...(k?[f(fx.otherBase(t,u,n).rho,3),f(fx.otherBase(t,u,n,1).rho,3)]:[sign(fx.corr(t,u,n)-fx.corr(t,u,n,1),3)])]),1)}
      ${note("Ein hoher Gleichlauf kann durch dieselbe Kurswährung entstehen. Bei acht Währungen gibt es höchstens sieben unabhängige Wechselkursdimensionen.")}
      ${more("Messung und Grenzen","<p>Jeder Tag steht für eine beobachtete Änderung von einer EZB-Feststellung zur nächsten. Wochenenden und Feiertage erhalten keine künstlichen Zwischenwerte. Pearson-Korrelation misst den linearen Zusammenhang. Das vorherige Fenster hat die gleiche Länge und enthält keine der aktuellen Einzelbewegungen. Die vier aktuellen Fenster überschneiden sich.</p>")}
    </div>
    <div class="panel vset">
      ${head("Stärkste Zusammenhänge mit "+label(t),"Nach Betrag der Korrelation sortiert · "+s.n+" Tage")}
      ${table(["Reihe","Zuletzt","Davor"],list.slice(0,7).map(([v,x,y])=>[`<button class="pick" data-field="comp" data-val="${v}" aria-pressed="${v===u}">${label(v)}</button>`,f(x,3),f(y,3)]),1)}
      <p class="small">${s.basket?"Jeweils relativ zum eigenen Siebenerkorb.":"Je Paar erscheint eine Quotierung. Beide Richtungen stehen oben zur Auswahl."} Über den Reihennamen änderst du den Vergleich.</p>
    </div>
   </div>
  </div>`;
}
function histogram(){
  const el=$("histogram");if(!el)return;
  const w=Math.floor(el.getBoundingClientRect().width);
  if(w<80)return;
  const h=227, y0=18,y1=186, x0=12, x1=w-12, a=D.loss[current()],values=a.freq;
  const dx=(x1-x0)/values.length, mx=Math.max(...values);
  const x=v=>x0+(1+(v+3)/.2)*dx;
  const threshold=a[s.level][0];
  const marker=Math.max(x0,Math.min(x1,x(threshold)));
  $("peak").textContent="Höchste Säule · "+mx+" Fälle";
  const axis=[-3,-2,-1,0,1,2,3].filter(v=>w>405||v%2!==0||v===0);
  el.innerHTML=`<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">
   ${values.map((z,i)=>{
    const y=y1-(y1-y0)*z/mx;
    const l=i===0?"unter −3 %":i===values.length-1?"ab 3 %":f(D.bins[i-1],1)+" bis unter "+pct(D.bins[i],1);
    return `<rect x="${x0+i*dx+1}" width="${Math.max(1,dx-2)}" y="${y}" height="${y1-y}" rx="2" fill="${i>0&&D.bins[i-1]>=threshold?"var(--amber)":"var(--ac)"}"><title>${l} · ${z} Fälle</title></rect>`;
   }).join("")}
   <line class="grid" x1="${x0}" x2="${x1}" y1="${y1+.5}" y2="${y1+.5}"/>
   <line x1="${marker}" x2="${marker}" y1="13" y2="${y1}" stroke="var(--amber)" stroke-dasharray="4 3" stroke-width="1.7"/>
   <text x="${marker}" y="10" text-anchor="middle">VaR</text>
   ${axis.map(z=>`<text x="${x(z)}" y="207" text-anchor="${z===-3?"start":z===3?"end":"middle"}">${f(z,0)}%</text>`).join("")}
  </svg>`;
}
function loss(){
  s.amount=Object.hasOwn(s.byUnit,s.quote)?s.byUnit[s.quote]:10000;
  const lev=s.level, count=lev===95?50:10,t=current(),r=D.loss[t],vals=r[lev];
  const n=D.exceptions[t][lev===95?0:1], data=D.breaches[lev],worst=r.worst;
  const enter=s.basket?`<strong>Indexstart 100</strong>`:`<label class="field">Beispielwert in ${s.quote}<input type="number" inputmode="decimal" min="0.01" step="0.01" max="1000000000" id="amount" value="${s.amount??""}" aria-describedby="validation" autocomplete="off"></label>`;
  return `<div class="section">
   <div class="panel vset">
    ${head("Value at Risk · "+label(t),"1.000 Bewegungen vom "+day(D.anchor)+" bis "+day(D.last))}
    <div class="tools">${enter}<div class="stack"><span class="small">Konfidenzniveau</span>${group("Konfidenzniveau","level",[[95,"95 %"],[99,"99 %"]])}</div></div>
    <div id="validation" role="alert"></div>
    <div id="money" aria-live="polite"></div>
    <div class="small">${s.basket?"Der Korb ist ein relativer Vergleichsindex. Die Rechnung erfolgt in Indexpunkten.":"Eine gehaltene Basiswährung "+s.base+" mit einem Anfangswert in "+s.quote+". Ohne Hebel. Jede Kurswährung hat einen eigenen Beispielwert. Der Ausgangswert ist jeweils 10.000. Es erfolgt keine Umrechnung."}</div>
   </div>
   <div class="side">
    <section class="panel vset">
      ${head("Tägliche Verlustverteilung","Links stehen Zuwächse, rechts Verluste. Jeder Balken zählt Bewegungen.")}
      <div class="statline small"><span id="peak"></span><span>Verlust je Schritt</span></div>
      <div id="histogram" class="chart" role="img" aria-label="Histogramm der Verluste. VaR ${pct(vals[0])}, Mittel der schlechtesten ${count} Verluste ${pct(vals[1])}"></div>
      <p class="small">Klassenbreite 0,2 Prozentpunkte. Die Ränder sammeln Werte unter −3 % und ab +3 %. Die Linie zeigt die Schwelle. Orange markiert ganze Klassen darüber.</p>
      ${note(`<strong>Was geschah in den schwersten ${count} Fällen?</strong> Der Verlust betrug im Schnitt ${pct(vals[1])}. Die VaR-Schwelle von ${pct(vals[0])} kann überschritten werden.`)}
      ${more("Rang und Verlustmaß",`<p>Pro Schritt gilt Verlust = 1 − Endwert / Anfangswert. Die ${lev*10}. Beobachtung der aufsteigend sortierten 1.000 Verlustwerte ist die VaR-Schwelle. Der Expected Shortfall entspricht dem Durchschnitt der ${count} höchsten Werte, einschließlich eventueller Gleichstände nach Rang.</p><p>Die Umkehrung des Wechselkurses wechselt die Rechnungseinheit mit. Ein Verlust von 10 % entspricht beim Kehrwert einem Zuwachs von etwa 11,11 %.</p>`)}
    </section>
    <section class="panel vset">
      ${head("Vergleich mit der Historie","Ein Referenzschritt, auch über Wochenenden und Feiertage")}
      ${pairs([["Schwerster Verlust der letzten 1.000",pct(r.recent)],["Schwerster Verlust seit "+day(D.first),pct(worst[0])],[day(worst[1])+" bis "+day(worst[2]),`<span id="historic"></span>`]])}
      <h3>Rücktest · ${label(t)}</h3>
      ${pairs([["Über der rückgerechneten Schwelle",n+" von "+D.reviewN],["Beobachtet",pct(100*n/D.reviewN)],["Vergleichswert",pct(100-lev,0)]])}
      <p class="small">${D.reviewN} Bewegungen vom ${day(D.reviewStart)} bis zum ${day(D.reviewEnd)}. Jede Schwelle verwendet nur 1.000 frühere Bewegungen mit zwei Schritten Abstand zum Start. Grundlage ist die Historie bis zum ${day(D.last)}. Frühere Veröffentlichungsstände können abweichen.</p>
      ${note("Der schwerste historische Verlust ist keine Obergrenze für künftige Verluste. Bewegungen innerhalb des Tages bleiben unberücksichtigt.",true)}
    </section>
   </div>
   <div class="panel vset">
    ${head("Treten Verluste gemeinsam auf?","Getrennte Kontrolle über 28 Paare in der Standardquotierung · "+lev+" %")}
    <div class="kvs"><div><span class="quiet">Alle Überschreitungen</span><strong class="value">${f(data[0],0)} von ${f(data[1],0)}</strong></div><div><span class="quiet">Betroffene Tage</span><strong class="value">${data[3]} von ${D.reviewN}</strong></div><div><span class="quiet">Gleichzeitig betroffen</span><strong class="value">Bis zu ${data[2]} Paare</strong></div></div>
    ${table(["Situation im selben Paar","Folgefälle","Davon über VaR","Anteil"],data.slice(4).map(([num,den],i)=>[i===0?"Voriger Referenzschritt über VaR":"Voriger Referenzschritt bis VaR",f(den,0),f(num,0),den?pct(100*num/den):"–"]))}
    <p class="small">Eine Überschreitung zählt nur bei einem Verlust oberhalb der jeweiligen Schwelle. Paare mit gemeinsamen Währungen sind voneinander abhängig. Wenige Fälle erlauben keine verlässliche Aussage zur Häufigkeit.</p>
   </div>
  </div>`;
}
function updateMoney(){
  const t=current(),level=s.level,r=D.loss[t],field=$("amount");
  const val=s.basket?100:field.valueAsNumber;
  const valid=s.basket||field.validity.valid&&val>=.01&&val<=1e9;
  const unit=s.basket?"Pkt.":s.quote;
  if(!s.basket){s.amount=valid?val:null;s.byUnit[s.quote]=s.amount}
  const values=valid?fx.money(t,level,val):null;
  $("validation").textContent=values?"":"Gib einen Wert von 0,01 bis 1.000.000.000 mit höchstens zwei Nachkommastellen ein.";
  const out=x=>values?f(x)+" "+unit:"–";
  const heads=[["Value at Risk",r[level][0],values?.[0]],["Expected Shortfall",r[level][1],values?.[1]],["Maximum · 1.000 Schritte",r.recent,r.recent*val/100]];
  $("money").innerHTML=`<div class="kvs">${heads.map(([h,p,v])=>`<div><span class="quiet">${h}</span><span class="value">${pct(p)}</span><strong class="amount ac">${out(v)}</strong></div>`).join("")}</div>`;
  $("historic").textContent=out(val*r.worst[0]/100);
}


function monte(){
  const t=current(), q=fx.scenarios(t,s.block,s.steps),a=q.map(row=>row.at(-1));
  const text=s.block===5?"Fünferblöcke":"Einzeltage";

  return `<div class="section">
   <div class="panel vset">
    ${head("Monte Carlo · "+label(t),"10.000 simulierte Verläufe aus historischen Daten · Änderung gegenüber dem Start")}
    <div class="statline">
      <div class="tools"><span class="quiet">Horizont</span>${group("Schritte ab Start","steps",[5,10,20,60])}</div>
      ${group("Gemeinsame Stichproben","block",[[5,"Fünferblöcke"],[1,"Einzeltage"]])}
    </div>
    <div class="kvs">
     ${[0,2,4].map((j,i)=>`<div><span class="small">${["5. Perzentil","Median","95. Perzentil"][i]} · Schritt ${s.steps}</span><strong class="number${i===1?" ac":""}">${delta(a[j])}</strong><span class="small">Index ${f(100+a[j])} bei Start 100</span></div>`).join("")}
    </div>
    <div class="legend"><span class="key band">Mittlere 90 %</span><span class="key deep">Mittlere 50 %</span><span class="key">Median</span></div>
    ${chartMarkup("Punktweise Änderung gegenüber dem Ausgangswert. Mit Pfeiltasten Werte erkunden.")}
    ${note(`<strong>${text} · ${s.steps} Schritte</strong> Die Bänder beschreiben jeden Endpunkt einzeln. Ein ganzer Pfad kann das Band unterwegs verlassen. Die Mitte ist kein Kursziel.`)}
   </div>
   <div class="side equal">
    <article class="panel vset">
      ${head("Was wird simuliert?",dir(t))}
      <p>Die Stichprobe umfasst 1.000 gemeinsame Bewegungen vom ${day(D.anchor)} bis zum ${day(D.last)}. Jede Ziehung gilt für alle acht Währungen. So bleiben die Wechselkursbeziehungen innerhalb jedes Pfades erhalten.</p>
      <p>${s.block===5?"Zusammenhängende Fünferblöcke bewahren kurze Folgen ruhiger oder unruhiger Tage. Es gibt 996 mögliche Blockanfänge.":"Jeder Schritt stammt aus einem einzeln gezogenen Tag. Zeitliche Abhängigkeiten über mehrere Tage gehen dabei verloren."}</p>
      ${more("Zentrierung und Wiederholbarkeit","<p>Die logarithmische Veränderung wird an jeder Blockposition um den Mittelwert aller zulässigen Ziehungen dieser Position zentriert. Im Ziehungsmodell ist der Erwartungswert der logarithmischen Änderung je Position null. Die 10.000 simulierten Verläufe können davon leicht abweichen. Das erzwingt weder einen Median von null noch einen konstanten erwarteten Kurs.</p><p>Die Startstellen werden mit Zurücklegen gezogen. Innerhalb eines Blocks gibt es keinen Sprung vom Archivende zum Anfang. Randtage können in Fünferblöcken seltener vorkommen. Feste Ziehungen halten den Vergleich beim Währungswechsel stabil. Die Zahl der Pfade vergrößert den Informationsgehalt der Historie nicht.</p><p>Alle Bänder sind Quantile kumulierter Logänderungen, zurückgerechnet auf relative Änderungen. Keine Modellierung von Spreads, Zinsdifferenzen, Wochenendeffekten oder noch nie beobachteten Schocks.</p>")}
    </article>
    <section class="panel vset">
      ${head("Szenarien je Horizont","Änderung relativ zum Start · "+text)}
      ${table(["Schritte","5. Perzentil","Median","95. Perzentil"],[5,10,20,60].map(h=>{
        const z=fx.scenarios(t,s.block,h);
        return [(h===s.steps?"✓ ":"")+h,...[0,2,4].map(i=>delta(z[i].at(-1)))];
      }),2)}
      <p class="small">Die mittleren 90 % beschreiben die simulierten Werte. Die tatsächliche Entwicklung kann auch außerhalb dieses Bereichs liegen. Die Intervalle sind keine garantierten Verlustgrenzen.</p>
    </section>
   </div>
  </div>`;
}
function bar(a,b,share,labelText){
  const u=Math.min(1,Math.max(0,share)),w=300*u;
  return `<div><div class="statline"><strong>${labelText}</strong></div>
   ${share>=0&&share<=1?`<svg class="split" viewBox="0 0 300 12" preserveAspectRatio="none" aria-hidden="true"><rect x="0" y="0" width="300" height="12" rx="3" fill="var(--blue)"/><rect x="0" y="0" width="${w}" height="12" rx="3" fill="var(--ac)"/><path d="M150 0V12" stroke="var(--panel)" stroke-width="1.5"/></svg>`:""}
   <div class="statline"><span class="key">${a} · ${pct(share*100,1)}</span><span class="key second">${b} · ${pct((1-share)*100,1)}</span></div>
  </div>`;
}
function mix(){
 const a=s.base,b=s.other,q=s.quote;
 return `<div class="section">
  <article class="panel vset">
    ${head("Risk Parity · "+a+" und "+b,"Bewertet in "+q+" · "+s.mixWindow+" gleichzeitige einfache Tagesänderungen ab "+day(D.days[s.mixWindow][1]))}
    <div class="stack"><div class="statline"><label for="slider"><strong>Beispielanteil ${a}</strong></label><output id="ap" for="slider"></output></div>
     <input id="slider" type="range" min="0" max="100" step="1" value="${s.mix}">
     <div class="statline small"><span>Nur ${b}</span><span>Nur ${a}</span></div>
    </div>
    <div id="mixResult" aria-live="polite"></div>
    <div class="small">Der Modellmix setzt die Kapitalgewichte nach jedem Schritt zurück. Die zweite Rechnung verteilt die historische Schwankung auf zwei gleich große Risikobeiträge. Beide Varianten haben insgesamt 100 % Kapitalanteil. Es wird keine Zielrendite vorgegeben.</div>
  </article>
  <div class="side equal">
   <section class="panel vset">
    ${head("Wofür der Vergleich nützt","Konzentration erkennen · keine Positionsvorgabe")}
    <div id="mixSummary"></div>
    <div class="statline"><span class="small">Korrelation der Tagesänderungen</span>${periodsControl()}</div><div class="statline"><strong>${a}/${q} und ${b}/${q}</strong><strong class="value ac">${f(fx.corr(a+q,b+q,s.n),3)}</strong></div><p class="small">Die Korrelation der Logänderungen nutzt ${s.n} Tage. Die Risikobeiträge nutzen das oben eingestellte eigene Risikofenster und einfache Änderungen.</p>
    <p>Ein Kapitalanteil von 50 % kann mehr oder weniger als die Hälfte zur Schwankung beitragen. Wenn sich die beiden Reihen gegenläufig bewegen, sind auch negative Beiträge möglich.</p>
    ${more("Wie die Beiträge entstehen","<p>Die Kovarianz einfacher Bewegungen bezieht sich auf dieselbe Kurswährung. Für jeden Anteil wird sein Gewicht mit seiner Kovarianz zum Gesamtmix multipliziert und durch die Gesamtvarianz geteilt. Das entspricht dem relativen Euler-Beitrag zur Portfolioschwankung.</p><p>Zwei Währungen leisten gleiche Risikobeiträge, wenn ihre positiven Kapitalgewichte umgekehrt proportional zu ihren jeweiligen Einzelvolatilitäten sind. Das gilt bei positiver Gesamtvarianz. Der Modellmix wird nach jedem Referenzschritt wieder auf die gleichen Kapitalgewichte gesetzt. Zinsen, Finanzierung und Kosten bleiben außen vor. Mehrere Paare mit verschiedenen Bezugswährungen lassen sich auf diese Weise nicht einfach addieren.</p>")}
   </section>
   <section class="panel vset">
    ${head("Wie stark wirkt das Zeitfenster?","Gleiche Risikobeiträge auf Basis der bisherigen Bewegungen")}
    ${table(["Tage","Anteil "+a,"Anteil "+b,"Schwankung p. a."],mixWindows.map(n=>{
      const r=fx.mix(a,b,q,n).balanced;
      return [(n===s.mixWindow?"✓ ":"")+n,pct(100*r.p,1),pct(100*(1-r.p),1),pct(r.vol)];
    }),1)}
    <p class="small">Die Anteile ergeben sich aus der Schwankung jeder Währung in ${q}. Mit einem kürzeren Zeitraum reagieren sie stärker auf einzelne Bewegungen. Die nächste Periode kann anders verlaufen.</p>
   </section>
  </div>
 </div>`;
}
function showMix(){
 const a=s.base,b=s.other,q=s.quote;
 s.mix=Number($("slider").value);
 $("ap").textContent=pct(s.mix,0);
 const m=fx.mix(a,b,q,s.mixWindow,s.mix/100);
 $("mixResult").innerHTML=`<div class="side equal">${[m.given,m.balanced].map((r,i)=>`<div class="note vset">
  <h3>${i===0?"Eigene Aufteilung":"Vergleich bei gleichen Beiträgen"}</h3>
  ${bar(a,b,r.p,"Kapitalanteile")}
  ${bar(a,b,r.first,"Risikobeiträge")}
  <div class="statline"><span>Schwankung pro Jahr</span><strong class="value">${pct(r.vol)}</strong></div>
  </div>`).join("")}</div>`;
 $("mixSummary").innerHTML=pairs([[a+"/"+q+" · Volatilität p. a.",pct(m.a)],[b+"/"+q+" · Volatilität p. a.",pct(m.b)]]);
}


function regime(){
 const code=fx.canonical(current()),v=D.vol[code],states=D.phases[code],dt=D.dates.slice(-60);
 const subset=Object.keys(D.phases).filter(k=>k.length===code.length);
 const freq=labels.map((_,j)=>states.filter(x=>x===j).length);
 function streak(a){let n=1;while(n<a.length && a.at(-n-1)===a.at(-1))n++;return n}
 const duration=streak(states);
 const changeList=subset.map(k=>[k,D.phases[k],D.vol[k].percentile])
   .sort((a,b)=>streak(a[1])-streak(b[1])||b[2]-a[2]||a[0].localeCompare(b[0]));
 const unit=s.basket?"Währungen":"Paare";
 function trail(a) {
  return `<span class="trail" aria-label="${a.filter(x=>x===2).length} von 60 Referenztagen mit erhöhter Volatilität">${a.map((n,i)=>`<i class="z${n}" title="${day(dt[i])} · ${labels[n]}"></i>`).join("")}</span>`;
 }
 const half=Math.ceil(changeList.length/2);
 function tablePart(part,first){
   return `<div class="wrap-table"><table class="data phases" aria-label="${unit} · Rang ${first} bis ${first + part.length - 1}"><thead><tr><th scope="col">${s.basket?"Währung":"Paar"}</th><th scope="col">Zuletzt</th><th scope="col">Verlauf · 60 Tage</th><th scope="col" title="Dauer in Referenztagen">Tage</th><th scope="col">Perzentil</th></tr></thead><tbody>
    ${part.map(([k,a,p])=>`<tr class="${code===k?"chosen":""}"><td><button class="pick" type="button" data-phase="${k}" aria-label="Schwankungsphase ${label(k)}" aria-pressed="${code===k}">${s.basket?k:label(k)}</button></td><td>${status(a.at(-1))}</td><td>${trail(a)}</td><td>${streak(a)===60?"≥ ":""}${streak(a)}</td><td>${f(p,1)}</td></tr>`).join("")}
    </tbody></table></div>`;
 }
 const status=n=>`<span class="tag ${["","normal","warm"][n]}">${labels[n]}</span>`;
 return `<div class="section">
   ${tiles([["Schwankungsphase",labels[v.state],label(current()),["ac","blue","amber"][v.state]],
   ["Dauer der Phase",(duration===60?"≥ ":"")+duration+(duration===1?" Tag":" Tage"),"Bis zum "+day(D.last)],
   ["20-Tage-Volatilität",pct(v.a.at(-1)),"Annualisiert"],
   ["Perzentil",f(v.percentile,1),"Unter 756 früheren Werten"]])}
   <section class="panel vset">
     ${head("Phasenverlauf · "+label(current()),"60 Beobachtungen · "+day(dt[0])+" bis "+day(dt.at(-1)))}
     <div class="legend">${labels.map((l,i)=>`<span class="key ${["","second","last"][i]}">${l} · ${freq[i]} ${freq[i]===1?"Tag":"Tage"}</span>`).join("")}</div>
     <div class="selectedTrail">${trail(states)}<input type="range" id="phaseDay" min="0" max="59" value="${s.phaseIndex}" aria-label="Tag im Phasenverlauf" aria-describedby="phaseNote"></div>
     <div id="phaseNote" class="mapread" aria-live="polite"></div>
     <div class="small">Je Tag wird die annualisierte Schwankung der letzten 20 Bewegungen mit 756 vorherigen Werten derselben Reihe verglichen. Unter dem 20. Perzentil gilt sie als ruhig, über dem 80. als erhöht. Die Einordnung beschreibt die Schwankung. Eine Kursrichtung lässt sich daraus nicht ableiten.</div>
   </section>
   <section class="panel vset">
    ${head("Phasenwechsel im Vergleich",unit+" mit dem jüngsten Wechsel zuerst · Reihenfolge je Spalte von oben nach unten")}
    <div class="phaseLists">${tablePart(changeList.slice(0,half),1)}${tablePart(changeList.slice(half),half+1)}</div>
    <p class="small">Jeder Strich steht für einen gemeinsamen EZB-Referenztag. Die Spalte „Tage“ zählt die Dauer der aktuellen Phase im sichtbaren Fenster. Die Phasen bleiben beim Umkehren eines Paares gleich.</p>
   </section></div>`;
}
function phaseReadout(){
 const code=fx.canonical(current()),i=Number($("phaseDay").value),i252=252-60+i;
 s.phaseIndex=i;
 const when=day(D.dates[i252]),stateName=labels[D.phases[code][i]];
 $("phaseDay").setAttribute("aria-valuetext",when+" · "+stateName);
 $("phaseNote").innerHTML=`<strong>${when}</strong><span>${stateName}</span><span>20 Tage · <strong>${pct(D.vol[code].a[i252])}</strong></span><span>60 Tage · <strong>${pct(D.vol[code].b[i252])}</strong></span>`;
}
$("fx").addEventListener("input",ev=>{if(ev.target.id==="phaseDay")phaseReadout()});


function draw(){
 if(s.tab==="overview")lineChart(D.vol[fx.canonical(current())]);
 if(s.tab==="mc")lineChart(fx.scenarios(current(),s.block,s.steps),true);
 if(s.tab==="loss")histogram();
 if(s.tab==="phase")phaseReadout();
}
function render(){
 prepareComparison();
 if(s.tab==="mix" && s.other===s.quote)s.other=alternative(s.base,s.quote);
 $("nav").innerHTML=tabs.map(([id,text])=>btn(text,"tab",id,s.tab===id)).join("");
 renderFilters();
 $("main").innerHTML=({overview,compare,vol:volatility,loss,mc:monte,mix,phase:regime})[s.tab]();
 if($("large"))enableMap();
 if(s.tab==="loss")updateMoney();
 if(s.tab==="mix")showMix();
 draw();
 $("sr").textContent=tabs.find(x=>x[0]===s.tab)[1]+(", "+(s.tab==="mix"?s.base+" und "+s.other+" in "+s.quote:label(current())))+".";
}
function change(k,v){
 if(k==="modeMap"&&["map","detail"].includes(v)){s.modeMap=v}
 else if(k==="ranking"&&["ratio","a","b","rank"].includes(v)){s.ranking=v}
 else if(k==="mode"){
   if(s.basket!==(v==="currency")){s.basket=v==="currency";prepareComparison(true)}
 }else if(k==="base"){
   if(v===s.quote)s.quote=s.base;
   s.base=v;prepareComparison(s.tab!=="compare");
 }else if(k==="quote"||k==="other"){
   s[k]=v;prepareComparison(s.tab!=="compare");
 }else if(k==="comp"){
   s.comp=v;
   if(s.basket || v.slice(3)===s.quote)s.other=v.slice(0,3);
 }else if(["n","mixWindow","steps","block","level"].includes(k)){
   s[k]=Number(v);
 }else if(k==="tab"&&tabs.some(x=>x[0]===v)){
   s.tab=v;
   if(v==="mix" && s.basket){s.basket=false;prepareComparison(true)}
 }
}
function refresh(find){
  render();
  if(find){
    const focus=Array.from(document.querySelectorAll("button,select")).find(find);
    if(focus)focus.focus({preventScroll:true});
  }
}
function fail(){
 $("main").innerHTML='<div class="panel" role="alert">Auswertung angehalten. Die geprüften Daten oder die Darstellung sind unvollständig.</div>';
 $("filter").replaceChildren();$("nav").replaceChildren();
}
$("fx").addEventListener("click",ev=>{
 const b=ev.target.closest("button");if(!b)return;
 const {field,val,cell,action}=b.dataset;
 try{
  if(field)change(field,val);
  if(cell)selectMatrix(cell.slice(0,3),cell.slice(3));
  if(action==="deepen"){s.comp=other();s.tab="compare";s.modeMap="detail"}
  if(action==="big"){s.comp=other();s.tab="compare";s.modeMap="map"}
  if(b.dataset.a)inspectSeries(b.dataset.a,b.dataset.b);
  if(b.dataset.vis)inspectSeries(b.dataset.vis);
  if(b.dataset.phase){inspectSeries(b.dataset.phase);s.tab="phase"}
  if(action==="flip"){[s.base,s.quote]=[s.quote,s.base];prepareComparison(s.tab!=="compare")}
  refresh(t=>t.tagName==="BUTTON" && (b.dataset.vis||b.dataset.phase||b.dataset.a||action==="big"||action==="deepen"?t.dataset.field==="tab"&&t.dataset.val===s.tab:cell?t.dataset.cell===cell:action?t.dataset.action===action:t.dataset.field===field&&t.dataset.val===val));
  if(field==="tab"||action==="deepen"||action==="big"||b.dataset.a||b.dataset.vis||b.dataset.phase)$("nav").scrollIntoView({block:"nearest"});
 }catch(e){fail()}
});
$("fx").addEventListener("change",ev=>{
 const t=ev.target,k=t.dataset.select;if(!k)return;
 try{change(k,t.value);refresh(el=>el.dataset.select===k)}catch(e){fail()}
});
$("fx").addEventListener("input",ev=>{
 if(ev.target.id==="amount")updateMoney();
 if(ev.target.id==="slider")showMix();
});
let prevWidth=0;
try{
 $("asof").textContent="Stand "+day(D.last);
 $("span").textContent=day(D.first)+" bis "+day(D.last);
 render();
 const observer=new ResizeObserver(list=>{
   const w=Math.round(list[0].contentRect.width);
   if(w>0 && w!==prevWidth){prevWidth=w;draw()}
 });
 observer.observe($("main"));
}catch(e){fail()}

function corrLines(t,u,k){
  const n=s.n, v1=fx.corr(t,u,n),v0=fx.corr(t,u,n,1);
  const rows=[["Jetzt",v1],["Davor",v0],...(k?[["Korb",k.rho]]:[])];
  return `<div class="strips"><div class="strip small"><span></span><div class="statline"><span>−1</span><span>0</span><span>+1</span></div><span></span></div>${rows.map(([lab,v],i)=>
     `<div class="strip"><span>${lab}</span><svg height="16" viewBox="0 0 400 16" preserveAspectRatio="none" aria-hidden="true">
     <rect x="0" y="2" width="400" height="12" rx="3" fill="var(--soft)"/>
     <rect x="${200+Math.min(0,v)*200}" y="2" width="${Math.abs(v)*200}" height="12" rx="3" fill="${["var(--ac)","var(--muted)","var(--blue)"][i]}"/>
     <line x1="200" x2="200" y1="0" y2="16" stroke="var(--muted)" stroke-width="1.25"/></svg><strong>${f(v,3)}</strong></div>`).join("")}</div>`;
}

function largeMap(){
  const names=s.basket?C:Object.keys(D.vol).filter(t=>t.length===6),step=s.n;
  const tagged=fx.canonical(current()),compared=fx.canonical(s.comp);
  const title=s.basket?"Acht Währungen im Vergleich":"Alle 28 Währungspaare";
  const tip=s.basket?"Jeweils relativ zum eigenen gleich gewichteten Siebenerkorb.":"Jedes Paar erscheint in einer festen Quotierung. Der Kehrwert eines Paares ändert das Vorzeichen.";
  const tag=t=>s.basket?t:label(t);
  const keys=names.map(t=>`<th scope="col" data-col-label="${t}"><span>${tag(t)}</span></th>`).join("");
  const rows=names.map((a,i)=>`<tr><th scope="row" data-row-label="${a}">${tag(a)}</th>${names.map((b,j)=>{
    if(a===b)return '<td><span class="centerCell">1</span></td>';
    const r=fx.corr(a,b,step),pressed=tagged===a&&compared===b||tagged===b&&compared===a;
    const desc=tag(a)+" und "+tag(b)+" · "+f(r,3);
    return `<td><button type="button" class="tile ${colorCell(r)}" data-a="${a}" data-b="${b}" data-i="${i}" data-j="${j}" aria-label="${desc}" aria-pressed="${pressed}" tabindex="${tagged===a&&compared===b?0:-1}">${f(r)}</button></td>`;
  }).join("")}</tr>`).join("");
  return `<section class="panel mapPanel stack">
   ${head(title,day(D.days[step][1])+" bis "+day(D.last)+" · "+step+" Tage aus "+(step+1)+" gemeinsamen Ständen",periodsControl())}
   <div id="matrixRead" class="mapread" aria-live="polite"></div>
   <div class="bigWrap"><table class="bigmap ${s.basket?"coins":"all28"}" id="large" aria-label="Pearson-Korrelationen über ${step} Tage"><thead><tr><th scope="col">ρ</th>${keys}</tr></thead><tbody>${rows}</tbody></table></div>
   <div class="statline small"><div class="scale"><span>−1</span><span class="ramp"></span><span>+1</span></div><span>Klick öffnet den Vergleich · Pfeiltasten wechseln das Feld</span></div>
   <p class="small">${tip} Acht Währungen liefern höchstens sieben unabhängige Wechselkursbewegungen. Die beiden umrandeten Felder kennzeichnen dieselbe Auswahl.</p>
   </section>`;
}
function showRelationship(t,u){
 const target=$("matrixRead");
 if(!target||target.dataset.last===t+u)return;
 const x=fx.corr(t,u,s.n),p=fx.corr(t,u,s.n,1),k=fx.otherBase(t,u,s.n);
 target.dataset.last=t+u;
 target.innerHTML=`<strong>${label(t)} und ${label(u)}</strong><span>Jetzt <strong>${f(x,3)}</strong></span><span>Davor <strong>${f(p,3)}</strong></span><span>Änderung <strong>${sign(x-p,3)}</strong></span><span>${k?`${k.currencies.length}er-Korb <strong>${f(k.rho,3)}</strong>`:"Keine gemeinsame Währungsseite"}</span>`;
 const root=$("large");
 root.querySelectorAll(".axisOn").forEach(el=>el.classList.remove("axisOn"));
 root.querySelector('[data-row-label="'+t+'"]').classList.add("axisOn");
 root.querySelector('[data-col-label="'+u+'"]').classList.add("axisOn");
}
function enableMap(){
 const root=$("large");
 showRelationship(fx.canonical(current()),fx.canonical(s.comp));
 function look(e){
   const b=e.target.closest(".tile");if(b)showRelationship(b.dataset.a,b.dataset.b);
 }
 root.addEventListener("pointerover",look);root.addEventListener("focusin",look);
 root.addEventListener("pointerleave",()=>{
   const focused=root.querySelector(".tile:focus");
   showRelationship(focused?focused.dataset.a:fx.canonical(current()),focused?focused.dataset.b:fx.canonical(s.comp));
 });
 root.addEventListener("keydown",ev=>{
   const focus=ev.target.closest(".tile");
   if(!focus)return;
   const dirs={ArrowLeft:[0,-1],ArrowRight:[0,1],ArrowDown:[1,0],ArrowUp:[-1,0]};
   if(!Object.hasOwn(dirs,ev.key))return;
   ev.preventDefault();
   const [m,n]=dirs[ev.key];let i=Number(focus.dataset.i)+m,j=Number(focus.dataset.j)+n;
   if(i===j){i+=m;j+=n}
   const node=root.querySelector('[data-i="'+i+'"][data-j="'+j+'"]');
   if(node){
     const old=root.querySelector('.tile[tabindex="0"]');if(old)old.tabIndex=-1;
     node.tabIndex=0;node.focus();
   }
 });
}
function inspectSeries(t,u){
 if(t.length===6){s.base=t.slice(0,3);s.quote=t.slice(3);s.basket=false}
 else{s.base=t;s.basket=true;if(s.quote===s.base)s.quote=alternative(s.base)}
 if(u){s.tab="compare";s.modeMap="detail";s.comp=u;if(s.basket||u.slice(3)===s.quote)s.other=u.slice(0,3)}
 else{s.tab="overview";prepareComparison(true)}
}
function volatility(){
  const names=s.basket?C:Object.keys(D.vol).filter(t=>t.length===6);
  let rows=names.map(code=>{const v=D.vol[code],a=v.a.at(-1),b=v.b.at(-1);
    return {code,v,a,b,rank:v.percentile,ratio:a/b};
  });
  const denom=Math.max(...rows.map(r=>Math.max(...r.v.a.slice(-60))));
  rows.sort((a,b)=>b[s.ranking]-a[s.ranking]||a.code.localeCompare(b.code));
  function spark(v){
    const y=v.a.slice(-60);
    const points=y.map((p,i)=>fpoint(i*2)+","+fpoint(22-20*p/denom)).join(" ");
    return `<svg class="spark" viewBox="0 0 118 24" preserveAspectRatio="none" aria-hidden="true"><polyline points="${points}" stroke="var(--ac)" stroke-width="1.7" fill="none" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></svg>`;
  }
  function fpoint(v){return v.toFixed(2)}
  function part(items){
    return `<table class="data ladder"><thead><tr>${[s.basket?"Korb":"Paar","Verlauf","20","60","20 / 60","Perzentil","Phase"].map(t=>`<th scope="col">${t}</th>`).join("")}</tr></thead><tbody>${items.map(({code,v,a,b,ratio})=>`<tr class="${code===fx.canonical(current())?"chosen":""}">
     <td><button type="button" class="pick" data-vis="${code}" aria-label="Einzelansicht ${label(code)}">${s.basket?code:label(code)}</button></td>
     <td>${spark(v)}</td><td class="${s.ranking==="a"?"em":""}">${pct(a)}</td><td class="${s.ranking==="b"?"em":""}">${pct(b)}</td>
     <td class="${s.ranking==="ratio"?"em":""}">${f(ratio)}×</td><td class="${s.ranking==="rank"?"em":""}">${f(v.percentile,1)}</td><td><span class="tag ${v.state===2?"warm":v.state===1?"normal":""}">${["Ruhig","Mittel","Erhöht"][v.state]}</span></td></tr>`).join("")}</tbody></table>`;
  }
  const split=Math.ceil(rows.length/2);
  return `<section class="panel vset">
   ${head(s.basket?"Schwankungen der acht Währungen":"Schwankungen der 28 Paare","Annualisiert · absteigend sortiert · eine Reihe anklicken öffnet die Einzelansicht",group("Sortierung","ranking",[["a","20 Schritte"],["b","60 Schritte"],["ratio","20 / 60"],["rank","Perzentil"]]))}
   <div class="leader"><div>${part(rows.slice(0,split))}</div><div>${part(rows.slice(split))}</div></div>
   <p class="small">Die Linien zeigen die rollierende Schwankung über 20 Schritte an den letzten 60 Referenztagen. Gemeinsame Skala von 0 bis ${pct(denom)}. Ein Verhältnis über 1 bedeutet mehr Schwankung im kurzen Fenster. Das Perzentil ordnet jede Reihe anhand ihrer eigenen 756 früheren 20er-Werte ein.</p>
   <p class="small">${s.basket?"Jede Währung ist auf die übrigen sieben bezogen.":"Jedes Paar erscheint einmal. Die Schwankung logarithmischer Änderungen bleibt beim Umkehren gleich."} Eine hohe Schwankung hat keine feste Kursrichtung.</p>
  </section>`;
}
