/* Keep this KPI independent of optional map/chart rendering and legacy handlers. */
(()=>{
'use strict';
function start(){
 const host=document.getElementById('providerDirection'),selector=document.getElementById('windowSelect'),source=document.getElementById('dashboardData');
 if(!host||!selector||!source)return;
 let windows;try{windows=JSON.parse(source.textContent).windows||{};}catch{host.textContent='Provider data unavailable';return;}
 function update(){
  const period=windows[selector.value]||windows[Object.keys(windows)[0]];
  const providers=(period?.providers||[]).filter(row=>row.TrimmedMeanChangePct!==null&&row.TrimmedMeanChangePct!==undefined&&String(row.TrimmedMeanChangePct).trim()!==''&&Number.isFinite(Number(row.TrimmedMeanChangePct))&&(row.MatchedProducts===undefined||Number(row.MatchedProducts)>0));
  const counts={up:0,down:0,stable:0};
  for(const row of providers){const value=Number(row.TrimmedMeanChangePct);counts[value>.005?'up':value<-.005?'down':'stable']++;}
  host.textContent=providers.length?counts.up+' ↑ / '+counts.down+' ↓ · '+counts.stable+' stable':'No comparable providers';
  host.title=(period?.label||'Selected period')+' · provider overall trimmed-mean change; rising above +0.5%, falling below −0.5%, stable in between. Missing comparisons are excluded.';
 }
 selector.addEventListener('change',update);update();
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start,{once:true});else start();
})();
