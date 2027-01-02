"use strict";
// Business rules used by the local renderer and the independent numeric tests.
function fxAnalysis(model) {
  const c=model.ccy;
  const ordinary=t=>t.length===6;
  function flip(t){return ordinary(t)?t.slice(3)+t.slice(0,3):t}
  function canonical(t){
    if(!(c.includes(t.slice(0,3)) && (t.length===3 || (ordinary(t) && c.includes(t.slice(3)) && t.slice(3)!==t.slice(0,3))))) throw Error("Instrument");
    return Object.hasOwn(model.vol,t)?t:flip(t);
  }
  function vector(t) {
    canonical(t);
    return c.map(k=>k===t.slice(0,3)?1:!ordinary(t)?-1/7:k===t.slice(3)?-1:0);
  }
  function covariance(a,b,m) {
    let v=0;
    for(let i=0;i<8;i++)for(let j=0;j<8;j++)v+=a[i]*b[j]*m[i][j];
    return v;
  }
  function rho(a,b,m) {
    let x=covariance(a,a,m), y=covariance(b,b,m);
    if(!(x>0 && y>0))throw Error("Streuung fehlt");
    const s=covariance(a,b,m)/Math.sqrt(x*y);
    if(!Number.isFinite(s)||Math.abs(s)>1+1e-8)throw Error("Korrelation");
    return Math.max(-1,Math.min(1,s));
  }
  function corr(t,v,n,j=0){return rho(vector(t),vector(v),model.corr[n][j])}
  function otherBase(t,v,n,period=0){
    const A=[t.slice(0,3),t.slice(3)], B=[v.slice(0,3),v.slice(3)];
    if(ordinary(t)!==ordinary(v) || canonical(t)===canonical(v))return null;
    const common=ordinary(t)?A.find(k=>B.includes(k)):"";
    if(ordinary(t)&&!common)return null;
    const rest=c.filter(k=>!A.includes(k)&&!B.includes(k));
    function exposure(legs){
      const ext=legs.find(k=>k!==common), sign=legs[0]===ext?1:-1;
      return c.map(k=>sign*(k===ext?1:rest.includes(k)?-1/rest.length:0));
    }
    return {rho:rho(exposure(A),exposure(B),model.corr[n][period]),currencies:rest,common};
  }
  function scenarios(t,L,H){
    const base=canonical(t),inv=t!==base;
    if(![5,10,20,60].includes(H)||![1,5].includes(L))throw Error("Zeithorizont");
    return model.mc[L][base].map((_,i)=>[0,...model.mc[L][base][inv?4-i:i].slice(0,H)
      .map(x=>100*Math.expm1(inv?-x:x))]);
  }
  function mix(a,b,q,n,p=.5){
    if(a===b||a===q||b===q||![a,b,q].every(k=>c.includes(k)) || !Number.isFinite(p)||p<0||p>1)throw Error("Kombination");
    const m=model.mix[n][q],i=c.indexOf(a),j=c.indexOf(b);
    const v=m[i][i],w=m[j][j],u=m[i][j];
    if(!(v>0&&w>0&&v*w>u*u))throw Error("Kovarianz");
    const equal=Math.sqrt(w)/(Math.sqrt(v)+Math.sqrt(w));
    function profile(h){
      const one=h*(h*v+(1-h)*u), two=(1-h)*(h*u+(1-h)*w), s=one+two;
      if(!(s>0))throw Error("Gesamtrisiko");
      return {p:h,vol:Math.sqrt(s),first:one/s,second:two/s};
    }
    return {given:profile(p),balanced:profile(equal),corr:u/Math.sqrt(v*w),a:Math.sqrt(v),b:Math.sqrt(w)};
  }
  function money(t,level,nominal){
    if(![95,99].includes(level) || !Number.isFinite(nominal) || nominal<=0 || nominal>1e9) return null;
    const k=ordinary(t)?nominal:100;
    return model.loss[t][level].map(x=>x*k/100);
  }
  return {canonical,flip,vector,rho,corr,otherBase,scenarios,mix,money};
}
