/* Pure, deterministic grouping of aggregate product sales. No model or network. */
(function(root){
'use strict';
const areas={
'Asia':'AF AM AZ BH BD BT BN KH CN CY GE HK IN ID IR IQ IL JP JO KZ KW KG LA LB MO MY MV MN MM NP KP OM PK PS PH QA SA SG KR LK SY TW TJ TH TL TR TM AE UZ VN YE',
'Europe':'AL AD AT BY BE BA BG HR CZ DK EE FO FI FR DE GI GR GG VA HU IS IE IM IT JE XK LV LI LT LU MT MD MC ME NL MK NO PL PT RO RU SM RS SK SI ES SJ SE CH UA GB',
'Africa':'DZ AO BJ BW BF BI CV CM CF TD KM CG CD CI DJ EG GQ ER SZ ET GA GM GH GN GW KE LS LR LY MG MW ML MR MU YT MA MZ NA NE NG RE RW SH ST SN SC SL SO ZA SS SD TZ TG TN UG EH ZM ZW',
'Americas':'AI AG AR AW BS BB BZ BM BO BQ BR CA KY CL CO CR CU CW DM DO EC SV FK GF GL GD GP GT GY HT HN JM MQ MX MS NI PA PY PE PR BL KN LC MF PM VC SX SR TT TC US UY VE VG VI',
'Oceania':'AS AU CX CC CK FJ PF GU KI MH FM NR NC NZ NU NF MP PW PG PN WS SB TK TO TV UM VU WF'};
const region=new Map(Object.entries(areas).flatMap(([name,codes])=>codes.split(' ').map(code=>[code,name])));
const sum=(rows,field)=>rows.reduce((n,r)=>n+r[field],0);
function build(rows,{maxGroups=6,minUnits=20,minChangeUnits=5}={}){
 const remaining=new Map(rows.slice().sort((a,b)=>a.key.localeCompare(b.key)).map(r=>[r.key,r]));
 const selected=[];
 // Candidates are shared by both signs; each selected product is removed once.
 function candidates(sign){
  const pool=[...remaining.values()];const moving=pool.filter(r=>r.delta*sign>1e-9);
  const destinations=[...new Set(moving.map(r=>r.dest))].sort();
  const regions=[...new Set(moving.map(r=>region.get(r.dest)).filter(Boolean))].sort();
  const plans=[...new Set(moving.filter(r=>r.days>0).map(r=>r.plan))].sort();
  const geos=[{label:'All destinations',test:()=>true,kind:'all'},...destinations.map(dest=>({label:moving.find(r=>r.dest===dest).label.split(' · ')[0],test:r=>r.dest===dest,kind:'destination'})),...regions.map(area=>({label:area,test:r=>region.get(r.dest)===area,kind:'region'}))];
  const output=[];
  for(const geo of geos){
   const geoRows=pool.filter(geo.test);
   for(const plan of [null,...plans]){
    const base=geoRows.filter(r=>!plan||r.plan===plan);if(base.length<2)continue;
    const days=[...new Set(base.filter(r=>r.days>0).map(r=>r.days))].sort((a,b)=>a-b);
    const ranges=[null];for(let i=0;i<days.length;i++)for(let j=i;j<days.length;j++)ranges.push([days[i],days[j]]);
    for(const range of ranges){
     if(geo.kind==='all'&&!plan&&!range)continue;
     const members=range?base.filter(r=>r.days>=range[0]&&r.days<=range[1]):base;
     if(members.length<2)continue;
     const same=members.filter(r=>r.delta*sign>1e-9),opposite=members.filter(r=>r.delta*sign< -1e-9);
     if(same.length<2)continue;
     // Broad geographical labels must actually span several destinations.
     if(geo.kind==='region'&&new Set(members.map(r=>r.dest)).size<2)continue;
     const before=sum(members,'before'),after=sum(members,'after'),delta=sum(members,'delta');
     const gross=sum(same,'delta')*sign,opposing=-sum(opposite,'delta')*sign;
     const directionUnits=same.reduce((n,r)=>n+Math.abs(r.delta)*((sign<0?r.before/r.beforeRate:r.after/r.afterRate)||1),0);
     if(delta*sign<=0||gross/(gross+opposing)<.85||same.length/members.length<.6||Math.max(before,after)<minUnits||directionUnits<minChangeUnits)continue;
     const dominant=Math.max(...same.map(r=>Math.abs(r.delta)))/gross;
     if(dominant>.8)continue;
     const complexity=(geo.kind==='all'?0:1)+(plan?1:0)+(range?1:0);
     const breadth=new Set(members.map(r=>r.dest)).size;
     const sharedRegions=new Set(members.map(r=>region.get(r.dest)));
     const contextualRegion=geo.kind==='all'&&sharedRegions.size===1&&breadth>1?[...sharedRegions][0]:null;
     const sharedDays=new Set(members.map(r=>r.days));
     const contextualDay=!range&&sharedDays.size===1&&members[0].days>0?members[0].days+' days':null;
     const title=[geo.kind==='all'?contextualRegion:geo.label,plan,range?(range[0]===range[1]?range[0]+' days':range[0]+'–'+range[1]+' days'):contextualDay].filter(Boolean).join(' · ');
     // Penalize complicated explanations and cancellation inside a group.
     const score=Math.abs(delta)/(1+.18*Math.max(0,complexity-1))*(1-dominant*.15)*(gross/(gross+opposing))*(same.length/members.length);
     output.push({name:title,delta,before,after,beforeRate:sum(members,'beforeRate'),afterRate:sum(members,'afterRate'),members,score,complexity,breadth,coherence:gross/(gross+opposing),kind:'Pattern'});
    }
   }
  }
  return output.sort((a,b)=>b.score-a.score||a.complexity-b.complexity||a.name.localeCompare(b.name));
 }
 for(let i=0;i<maxGroups;i++){
  const choices=[...candidates(-1).slice(0,1),...candidates(1).slice(0,1)].sort((a,b)=>b.score-a.score||a.name.localeCompare(b.name));
  if(!choices.length)break;
  const group=choices[0];selected.push(group);group.members.forEach(r=>remaining.delete(r.key));
 }
 // Every residual change remains visible and reconciles, even when too small to group.
 for(const sign of [-1,1]){
  const rest=[...remaining.values()].filter(r=>r.delta*sign>1e-9).sort((a,b)=>Math.abs(b.delta)-Math.abs(a.delta)||a.key.localeCompare(b.key));
  if(!rest.length)continue;
  if(rest.length===1)selected.push({name:rest[0].label,delta:rest[0].delta,members:rest,kind:'Individual product'});
  else selected.push({name:sign<0?'Other declining products':'Other growing products',delta:sum(rest,'delta'),members:rest,kind:'Other changes'});
 }
 return selected.sort((a,b)=>a.delta-b.delta||a.name.localeCompare(b.name));
}
root.SalesMixGroups={build,region:code=>region.get(code)||null};
if(typeof module!=='undefined'&&module.exports)module.exports=root.SalesMixGroups;
})(typeof globalThis!=='undefined'?globalThis:this);
