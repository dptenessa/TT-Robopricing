"""Focused 4/8/12-week sales and price-position summary for Market Insights."""
from __future__ import annotations

from datetime import timedelta
from html import escape
import json


def render_pricing_focus(actions, country_names, as_of):
    """Render high-volume buyer-country/product combinations with current evidence."""
    try:
        import market_insights as mi
    except ImportError:
        from automation import market_insights as mi

    sales = mi._sales_mix_aggregate(
        mi._sales_file_path(), mi._sales_iso2, as_of,
        lookback_days=168, include_daily=True, apply_route_policy=False,
    )
    daily = [
        [stamp, origin, dest, plan, days, units]
        for (stamp, origin, dest, plan, days), units
        in sorted(sales.get("daily_skus", {}).items())
    ]
    origins = sorted({row[1] for row in daily if row[1] and row[1] != "unknown"})
    prices = [{
        "iso": row.get("iso"), "plan": row.get("plan"),
        "days": int(row.get("days") or 0), "currency": row.get("currency"),
        "gap": row.get("gap_value"), "current": row.get("current_value"),
        "benchmark": row.get("benchmark_value"), "floor": row.get("floor_value"),
        "status": row.get("status"),
    } for row in actions]
    data = json.dumps({
        "daily": daily, "prices": prices, "origins": origins,
        "names": country_names or {}, "as_of": str(sales.get("as_of") or as_of),
        "available": bool(sales.get("available")), "note": sales.get("note", "Sales export unavailable"),
    }, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    note = escape(str(sales.get("note", "Sales export unavailable")))
    return r'''<section class="card focus-pricing" id="pricing-focus">
<style>
.focus-pricing{border-top:5px solid #e20074}.focus-controls{display:flex;gap:14px;flex-wrap:wrap;align-items:end;margin:15px 0}.focus-controls label{display:grid;gap:5px;color:#66727f;font-size:12px}.focus-controls select{padding:9px 12px;border:1px solid #d8dee4;border-radius:7px;background:white}.focus-kpis{display:grid;grid-template-columns:repeat(3,minmax(130px,1fr));gap:10px;margin:14px 0}.focus-kpi{border-radius:9px;padding:12px;background:#f5f7f9}.focus-kpi b{display:block;font-size:22px}.focus-table td{padding:11px;vertical-align:middle}.focus-table th{white-space:nowrap}.focus-table td:first-child{min-width:185px}.focus-table tr.review{background:#fff0f0}.focus-table tr.upside{background:#eef8f1}.focus-table tr.monitor{background:#fbfaf4}.focus-table .decision{font-weight:700;border-radius:14px;padding:5px 9px;display:inline-block}.focus-table .review .decision{background:#fbd6d6;color:#9a1c1c}.focus-table .upside .decision{background:#d7f0df;color:#176b37}.focus-table .monitor .decision{background:#f4edcf;color:#715b08}.focus-method{margin-top:10px;color:#66727f;font-size:12px}@media(max-width:700px){.focus-kpis{grid-template-columns:1fr}.focus-table{font-size:12px}}
</style>
<h2>Where to review prices</h2><p class="chart-sub">Prioritized by buyer country, destination and pack. Sales compare the selected period with the immediately preceding period of equal length; price position uses the latest trusted comparable offers.</p>
<div class="focus-controls"><label>Period<select id="focus-window"><option value="28">4 weeks</option><option value="56">8 weeks</option><option value="84">12 weeks</option></select></label><label>Buyer country<select id="focus-origin"><option value="all">All buyer countries</option></select></label></div>
<div class="focus-kpis"><div class="focus-kpi"><b id="focus-review">0</b>Price position to review</div><div class="focus-kpi"><b id="focus-upside">0</b>Potential price increase candidates</div><div class="focus-kpi"><b id="focus-scope">0</b>Significant buyer-country packs</div></div>
<div class="table-wrap"><table class="focus-table"><thead><tr><th>Buyer country</th><th>Destination · pack</th><th>Units · period</th><th>Sales vs prior</th><th>Our price vs market</th><th>Decision cue</th></tr></thead><tbody id="focus-body"></tbody></table></div>
<p class="focus-method">'''+note+r''' Sales are shown only for products with matched pack and duration data. A minimum 5 units in either comparison period and above-median volume keeps the list focused. An increase cue is for commercial review, not an automatic recommendation; it requires stable sales, a trusted benchmark at least 10% below our price, and a known cost floor. Falling sales are not attributed to pricing.</p></section>
<script type="application/json" id="focus-data">'''+data+r'''</script>
<script>(()=>{const d=JSON.parse(document.getElementById('focus-data').textContent),period=document.getElementById('focus-window'),origin=document.getElementById('focus-origin'),body=document.getElementById('focus-body'),names=d.names||{};for(const x of d.origins||[])origin.add(new Option((names[x]||x)+' ('+x+')',x));const n=v=>Number(v||0),pct=v=>v===null||!isFinite(Number(v))?'—':(Number(v)>=0?'+':'')+(Number(v)*100).toFixed(0)+'%',prices=new Map((d.prices||[]).map(r=>[JSON.stringify([r.iso,r.plan,Number(r.days)]),r]));function render(){const days=Number(period.value),end=new Date(String(d.as_of).slice(0,10)+'T00:00:00Z'),cur=new Map(),prev=new Map();for(const [stamp,o,dest,plan,len,units] of d.daily||[]){if(origin.value!=='all'&&o!==origin.value)continue;const age=Math.floor((end-new Date(stamp+'T00:00:00Z'))/86400000);if(age<0||age>=days*2)continue;const key=JSON.stringify([o,dest,plan,Number(len)]),target=age<days?cur:prev;target.set(key,(target.get(key)||0)+n(units))}const keys=new Set([...cur.keys(),...prev.keys()]);let rows=[...keys].map(key=>{const[o,dest,plan,len]=JSON.parse(key),units=cur.get(key)||0,prior=prev.get(key)||0,p=prices.get(JSON.stringify([dest,plan,len]));return{o,dest,plan,len,units,prior,change:prior>0?units/prior-1:null,p}}).filter(r=>Math.max(r.units,r.prior)>=5);const volumes=rows.map(r=>Math.max(r.units,r.prior)).sort((a,b)=>a-b),median=volumes.length?volumes[Math.floor(volumes.length/2)]:0;rows=rows.filter(r=>Math.max(r.units,r.prior)>=median).map(r=>{const gap=r.p?.gap,known=gap!==null&&gap!==undefined&&r.p?.status!=='unknown',decline=r.change!==null&&r.change<=-.20,stable=r.change!==null&&r.change>-.20,upside=stable&&known&&gap<=-.10&&r.p?.floor!==null&&r.p?.floor!==undefined,review=known&&gap>.05;return {...r,kind:review?'review':upside?'upside':'monitor',cue:review?(decline?'Sales and price position weakened':'Our price is above benchmark') :upside?'Test a higher price':'Monitor / investigate'}}).sort((a,b)=>({review:0,upside:1,monitor:2}[a.kind]-{review:0,upside:1,monitor:2}[b.kind])||b.units-a.units);document.getElementById('focus-review').textContent=rows.filter(r=>r.kind==='review').length;document.getElementById('focus-upside').textContent=rows.filter(r=>r.kind==='upside').length;document.getElementById('focus-scope').textContent=rows.length;body.replaceChildren();for(const r of rows.slice(0,40)){const tr=document.createElement('tr');tr.className=r.kind;const cells=[(names[r.o]||r.o)+' ('+r.o+')',(names[r.dest]||r.dest)+' · '+r.plan+' · '+r.len+' days',Math.round(r.units).toLocaleString(),r.change===null?'No prior-period sales':pct(r.change),r.p&&r.p.gap!==null?pct(r.p.gap)+' vs benchmark':'No trusted benchmark',r.cue];cells.forEach((v,i)=>{const td=document.createElement('td');td.textContent=v;if(i===1&&r.p?.currency)td.title='Currency '+r.p.currency;if(i===5){const badge=document.createElement('span');badge.className='decision';badge.textContent=v;td.replaceChildren(badge)}tr.append(td)});body.append(tr)}if(!rows.length){const tr=document.createElement('tr'),td=document.createElement('td');td.colSpan=6;td.textContent=d.available?'No significant matched pack sales in this period.':'Sales are unavailable; check the configured sales export.';tr.append(td);body.append(tr)}}period.addEventListener('change',render);origin.addEventListener('change',render);render()})();</script>'''
