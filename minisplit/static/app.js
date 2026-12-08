(()=>{"use strict";
/* Runs as its own page, or as an add-on tab of the shed solar dashboard: that page copies <main>
   into a shadow root, loads this file through its own address, and hands the root over as hostRoot. */
const ROOT=document.currentScript.hostRoot||document, TOP=ROOT.host||document.documentElement;
const BASE=new URL(".",document.currentScript.src).pathname.replace(/\/$/,"");
const MODES=[["off","Off"],["heat","Heat"],["cool","Cool"],["auto","Auto"],["dry","Dry"],["fan_only","Fan"]];
const SCHED_MODES=[...MODES,["self_clean","Self-clean"]];
const FANS=[["auto","Auto"],["silent","Silent"],["low","Low"],["medium","Medium"],["high","High"],["turbo","Turbo"]];
const SWINGS=[["off","Fixed"],["vertical","Up/down"],["horizontal","Side to side"],["both","Both"]];
const PRESETS=[["none","None"],["eco","Eco"],["sleep","Sleep"],["boost","Boost"],["freeze","Freeze guard 46°"]];
const DAYS=["M","T","W","T","F","S","S"];
const MODEWORD={off:"Off",heat:"Heating to",cool:"Cooling to",auto:"Auto, holding",dry:"Drying",fan_only:"Fan only"};
const $=id=>ROOT.getElementById(id);
let state=null, sched=null, dirty=false, pendingTarget=null, targetTimer=null, hours=24, energyDays=[];

function opts(sel,list){sel.innerHTML="";for(const [v,t] of list){const o=document.createElement("option");o.value=v;o.textContent=t;sel.append(o)}}
opts($("fan"),FANS);opts($("swing"),SWINGS);opts($("preset"),PRESETS);
for(const [v,t] of MODES){const b=document.createElement("button");b.textContent=t;b.dataset.mode=v;b.setAttribute("aria-pressed","false");b.onclick=()=>control({mode:v});$("modes").append(b)}

async function api(path,body){
  const r=await fetch(BASE+path,body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const j=await r.json();
  if(!r.ok) throw new Error(j.error||r.statusText);
  return j;
}
function flash(msg){const b=$("banner");b.textContent=msg;b.classList.add("show");clearTimeout(flash.t);flash.t=setTimeout(()=>b.classList.remove("show"),6000)}
async function post(path,body){try{render(await api(path,body))}catch(e){flash(e.message)}}
const control=body=>post("/api/control",body);

function fmtTime(ms){return new Date(ms).toLocaleTimeString([], {hour:"numeric",minute:"2-digit"})}
function dayName(iso){const d=new Date(iso),t=new Date();if(d.toDateString()===t.toDateString())return "today";
  const tm=new Date(t);tm.setDate(t.getDate()+1);if(d.toDateString()===tm.toDateString())return "tomorrow";
  return d.toLocaleDateString([], {weekday:"long"})}
const money=(kwh,p)=>p?"$"+(kwh*p).toFixed(kwh*p<10?2:0):"";

/* dial: 270° arc from 61°F to 86°F */
const ARC_LEN=(270/360)*2*Math.PI*120, LO=61, HI=86;
$("arcfill").style.strokeDasharray=ARC_LEN;
function drawDial(target,room){
  const f=Math.min(1,Math.max(0,(target-LO)/(HI-LO)));
  $("arcfill").style.strokeDashoffset=ARC_LEN*(1-f);
  if(room!=null){const g=Math.min(1,Math.max(0,(room-LO)/(HI-LO))),a=(135+270*g)*Math.PI/180;
    $("roomtick").setAttribute("cx",150+120*Math.cos(a));$("roomtick").setAttribute("cy",135+120*Math.sin(a))}
}

function render(s){
  state=s;
  const st=s.status, m=st?st.effective_mode:"off";
  const cleaning=s.self_clean.running||(!!s.self_clean.started_at&&s.self_clean.running!==false);
  TOP.style.setProperty("--accent",cleaning?"var(--clean)":`var(--${m==="fan_only"?"fan":m})`);
  $("conn").className="conn "+(s.connected?"ok":"bad");
  $("conntext").textContent=s.connected?"Connected to unit":"No reply from unit";
  if(!s.connected) flash("No reply from the indoor unit. Check the serial cable and config.json.");
  if(st){
    $("modeword").textContent=cleaning?"Self-cleaning":MODEWORD[m]+(st.error?" (unit reports an error)":"");
    const shown=pendingTarget??st.target_f;
    $("setpoint").firstChild.textContent=shown;
    drawDial(m==="off"?LO:shown,st.indoor_f);
    $("indoor").textContent=st.indoor_f==null?"--":st.indoor_f.toFixed(1)+"°";
    $("outdoor").textContent=st.outdoor_f==null?"--":st.outdoor_f+"°";
    for(const b of $("modes").children) b.setAttribute("aria-pressed",b.dataset.mode===m);
    for(const k of ["fan","swing","preset"]) if(ROOT.activeElement!==$(k)) $(k).value=st[k];
    const guard=m==="heat"&&st.preset==="freeze";
    $("leave").setAttribute("aria-pressed",guard);
    $("leave").textContent=guard?"Freeze guard 46° is on. Back to heat":"Leaving: Freeze guard 46°";
  }
  $("hold").textContent=s.schedules_enabled?"Pause schedules":"Schedules paused";
  $("hold").classList.toggle("warn",!s.schedules_enabled);
  $("follow").textContent=!s.schedules_enabled?"On hold. Schedules won't change anything until you resume."
    : s.current_schedule?`Following "${s.current_schedule}".`:"No schedule has run yet.";
  const n=s.schedules_enabled&&s.next[0];
  $("nextline").textContent=n?`Next: ${n.name} ${dayName(n.at)} at ${fmtTime(n.at)}, ${n.mode==="off"?"off":n.mode==="self_clean"?"self-clean":n.target_f+"°F "+n.mode.replace("_"," ")}.`:"";
  $("safetyline").textContent=s.freeze_safety_f?`Freeze safety: if the room drops below ${s.freeze_safety_f}°F and the unit isn't heating, Freeze guard 46° turns on, even when it was switched off or schedules are paused.`:"Freeze safety is turned off in config.json.";
  $("timerline").textContent=s.off_at?`Turning off at ${fmtTime(s.off_at*1000)}.`:"No off timer set.";
  $("cancelTimer").style.display=s.off_at?"":"none";
  renderPower(s.power); renderClean(s.self_clean,cleaning);
  $("log").innerHTML="";
  for(const a of s.activity){const li=document.createElement("li");const t=document.createElement("time");t.textContent=a.t;const sp=document.createElement("span");sp.textContent=a.text;li.append(t,sp);$("log").append(li)}
  if(!dirty){sched=structuredClone(s.schedules);drawSchedules()}
}

function renderPower(p){
  const w=p.watts, rate=p.price_per_kwh;
  $("watts").firstChild.textContent=w==null?"--":Math.round(w);
  $("pulse").classList.toggle("on",w>20);
  $("meter").style.width=w==null?"0":Math.min(100,w/1500*100)+"%";
  $("powernote").textContent=p.supported===false?"Your unit doesn't report power":p.supported==null?"Waiting for the first reading":"Live, updates every 15 s";
  $("today").textContent=p.today_kwh.toFixed(p.today_kwh<10?2:1);
  $("monthlabel").textContent="kWh in "+new Date().toLocaleDateString([], {month:"short"});
  $("month").textContent=p.month_kwh.toFixed(p.month_kwh<100?1:0);
  $("todaycost").textContent=money(p.today_kwh,rate);
  $("monthcost").textContent=money(p.month_kwh,rate);
  const used=energyDays.filter(d=>d.kwh>0), avg=used.length?used.reduce((a,d)=>a+d.kwh,0)/used.length:0;
  $("avg").textContent=used.length?avg.toFixed(avg<10?2:1):"--";
  $("avgcost").textContent=used.length?money(avg,rate):"";
  if(ROOT.activeElement!==$("rate")) $("rate").value=rate??"";
}

function renderClean(c,cleaning){
  const box=$("clean"), btn=$("cleanbtn");
  box.classList.toggle("running",!!cleaning);
  btn.textContent=cleaning?"Stop self-clean":"Start self-clean";
  btn.classList.toggle("solid",!cleaning);
  let msg;
  if(cleaning&&c.started_at){const mins=Math.floor((Date.now()/1000-c.started_at)/60);
    msg=`Cleaning for ${mins} min. The unit turns itself off when it's done, usually within 45 minutes.`;
    $("cleanbar").style.width=Math.min(100,mins/45*100)+"%"}
  else if(cleaning) msg="Cleaning now. The unit turns itself off when it's done.";
  else if(c.supported===false) msg="Your unit didn't list self-clean as a feature. You can still try it; if nothing happens, use the remote's Self Clean button.";
  else msg="Dries and freshens the indoor coil, then turns the unit off.";
  $("cleanstate").textContent=msg;
}

/* setpoint +/-: batch quick taps into one command */
function nudge(d){
  if(!state||!state.status) return;
  pendingTarget=Math.min(86,Math.max(61,(pendingTarget??state.status.target_f)+d));
  $("setpoint").firstChild.textContent=pendingTarget;drawDial(pendingTarget,state.status.indoor_f);
  clearTimeout(targetTimer);
  /* a tap while the command is on its way starts a new timer: leave its pendingTarget alone */
  const mine=targetTimer=setTimeout(async()=>{const t=pendingTarget;await control({target_f:t});if(targetTimer===mine)pendingTarget=null},700);
}
$("up").onclick=()=>nudge(1);$("down").onclick=()=>nudge(-1);
for(const k of ["fan","swing","preset"]) $(k).onchange=e=>control({[k]:e.target.value});
/* one tap when leaving: Freeze guard from any mode, off included; a second tap goes back to heat at the setpoint from before */
$("leave").onclick=()=>control({preset:$("leave").getAttribute("aria-pressed")==="true"?"none":"freeze"});
$("hold").onclick=()=>post("/api/schedules_enabled",{enabled:!state.schedules_enabled});
$("resume").onclick=()=>post("/api/resume",{});
/* force a check now instead of waiting for the next poll; the Pi reopens the serial port if the unit was silent */
$("recheck").onclick=async()=>{const b=$("recheck");b.disabled=true;$("conntext").textContent="Checking…";
  try{render(await api("/api/refresh",{}));if(state.connected)$("banner").classList.remove("show");redraw()}
  catch(e){flash(e.message);if(state)render(state)}
  b.disabled=false};
$("display").onclick=()=>post("/api/display_toggle",{});
$("cleanbtn").onclick=()=>post("/api/self_clean",{start:!$("clean").classList.contains("running")});
$("saverate").onclick=()=>post("/api/settings",{price_per_kwh:$("rate").value});
for(const b of $("timer").children) b.onclick=()=>post("/api/off_timer",{minutes:+b.dataset.m});

/* schedule editor */
/* the bar by the Save button also carries the save result: an error stays until the next edit */
function setDirty(v,err){dirty=v;const b=$("savebar");clearTimeout(setDirty.t);b.classList.toggle("show",v);b.classList.toggle("bad",!!err);b.classList.remove("done");
  $("savemsg").textContent=err||"Unsaved schedule changes"}
function saved(){const b=$("savebar");$("savemsg").textContent="Schedules saved";b.classList.add("show","done");setDirty.t=setTimeout(()=>b.classList.remove("show","done"),2500)}
const hasTemp=s=>!["off","self_clean"].includes(s.mode);
function field(label,el){const l=document.createElement("label");l.className="f";l.textContent=label;l.append(el);return l}
function sel(list,val,on){const s=document.createElement("select");opts(s,list);s.value=val;s.onchange=()=>{on(s.value);setDirty(true)};return s}
function drawSchedules(){
  const box=$("schedules");box.innerHTML="";
  const sorted=[...sched].sort((a,b)=>a.time.localeCompare(b.time));
  if(!sorted.length){box.innerHTML='<p class="muted">No schedules yet. Add one and the unit will change on its own.</p>';return}
  for(const s of sorted){
    const wrap=document.createElement("div");wrap.className="sched"+(s.enabled?"":" disabled");
    const head=document.createElement("div");head.className="shead";
    const sw=document.createElement("button");sw.className="switch";sw.setAttribute("role","switch");sw.setAttribute("aria-checked",s.enabled);sw.setAttribute("aria-label","Enable "+s.name);
    sw.onclick=()=>{s.enabled=!s.enabled;setDirty(true);drawSchedules()};
    const name=document.createElement("input");name.type="text";name.value=s.name;name.setAttribute("aria-label","Schedule name");name.oninput=()=>{s.name=name.value;setDirty(true)};
    const del=document.createElement("button");del.className="iconbtn";del.textContent="✕";del.setAttribute("aria-label","Delete "+s.name);
    del.onclick=()=>{sched=sched.filter(x=>x!==s);setDirty(true);drawSchedules()};
    head.append(sw,name,del);
    const body=document.createElement("div");body.className="body";
    const days=document.createElement("div");days.className="days";
    DAYS.forEach((d,i)=>{const b=document.createElement("button");b.textContent=d;b.setAttribute("aria-label",["Mon","Tue","Wed","Thu","Fri","Sat","Sun"][i]);
      b.setAttribute("aria-pressed",s.days.includes(i));
      b.onclick=()=>{s.days=s.days.includes(i)?s.days.filter(x=>x!==i):[...s.days,i];b.setAttribute("aria-pressed",s.days.includes(i));setDirty(true)};days.append(b)});
    const grid=document.createElement("div");grid.className="sgrid";
    const t=document.createElement("input");t.type="time";t.value=s.time;t.onchange=()=>{s.time=t.value;setDirty(true)};
    const temp=document.createElement("input");temp.type="number";temp.min=61;temp.max=86;temp.value=s.target_f;temp.inputMode="numeric";temp.oninput=()=>{s.target_f=+temp.value;setDirty(true)};
    const climateOnly=[field("Temp °F (61–86)",temp),field("Fan",sel(FANS,s.fan,v=>{s.fan=v})),field("Preset",sel(PRESETS,s.preset,v=>{s.preset=v}))];
    grid.append(field("Time",t),field("Mode",sel(SCHED_MODES,s.mode,v=>{s.mode=v;drawSchedules()})));
    if(hasTemp(s)) grid.append(...climateOnly);
    body.append(days,grid);wrap.append(head,body);box.append(wrap);
  }
}
$("add").onclick=()=>{sched.push({id:"",name:"New schedule",enabled:true,time:"12:00",days:[0,1,2,3,4,5,6],mode:"heat",target_f:68,fan:"auto",preset:"none"});setDirty(true);drawSchedules()};
$("discard").onclick=()=>{setDirty(false);sched=structuredClone(state.schedules);drawSchedules()};
$("save").onclick=async()=>{
  const bad=sched.find(s=>hasTemp(s)&&!(s.target_f>=61&&s.target_f<=86));
  if(bad){setDirty(true,`"${bad.name}": the temperature must be 61 to 86 °F. For colder, use the preset Freeze guard 46°.`);return}
  try{const s=await api("/api/schedules",{schedules:sched});setDirty(false);render(s);saved()}catch(e){setDirty(true,e.message)}};

/* charts */
const NS="http://www.w3.org/2000/svg";
function el(tag,attrs,parent){const e=document.createElementNS(NS,tag);for(const k in attrs)e.setAttribute(k,attrs[k]);parent&&parent.append(e);return e}
function txt(parent,x,y,s,anchor="middle",fill="var(--muted)"){const t=el("text",{x,y,"text-anchor":anchor,fill,"font-size":11},parent);t.textContent=s;return t}

async function drawBars(){
  try{energyDays=await api("/api/energy?days=14")}catch(e){return}
  const svg=$("bars");svg.innerHTML="";
  const W=560,H=130,B=20,T=16,n=energyDays.length,gap=6,bw=(W-gap*(n-1))/n;
  const max=Math.max(0.5,...energyDays.map(d=>d.kwh));
  energyDays.forEach((d,i)=>{
    const h=(H-B-T)*d.kwh/max,x=i*(bw+gap),isToday=i===n-1;
    el("rect",{x,y:T,width:bw,height:H-B-T,rx:5,fill:"var(--sunk)"},svg);
    if(h>0) el("rect",{x,y:H-B-h,width:bw,height:h,rx:5,fill:isToday?"var(--volt)":"var(--muted)",opacity:isToday?1:.55},svg);
    const day=new Date(d.date+"T12:00");
    txt(svg,x+bw/2,H-5,isToday?"Today":day.toLocaleDateString([], {weekday:"narrow"}),"middle",isToday?"var(--ink)":"var(--muted)");
    if(isToday&&d.kwh>0) txt(svg,x+bw/2,H-B-h-5,d.kwh.toFixed(1),"middle","var(--ink)");
  });
  if(state) renderPower(state.power);
}

async function drawChart(){
  let rows;try{rows=await api("/api/history?hours="+hours)}catch(e){return}
  const svg=$("chart");svg.innerHTML="";
  const W=560,H=220,L=34,R=8,T=10,B=40,bandH=8;
  const now=Date.now(),t0=now-hours*3600e3;
  const pts=rows.map(r=>({t:new Date(r.time).getTime(),in:+r.indoor_f,sp:+r.target_f,out:r.outdoor_f===""?null:+r.outdoor_f,m:r.mode}));
  if(!pts.length){txt(svg,W/2,H/2,"History appears here after the first few minutes.").setAttribute("font-size",14);return}
  const vals=pts.flatMap(p=>[p.in,p.m==="off"?null:p.sp,p.out]).filter(v=>v!=null&&!isNaN(v));
  let lo=Math.floor(Math.min(...vals)/5)*5,hi=Math.ceil(Math.max(...vals)/5)*5;if(hi-lo<10)hi=lo+10;
  const x=t=>L+(t-t0)/(now-t0)*(W-L-R), y=v=>T+(hi-v)/(hi-lo)*(H-T-B);
  for(let v=lo;v<=hi;v+=5){el("line",{x1:L,x2:W-R,y1:y(v),y2:y(v),stroke:"var(--line)","stroke-width":1},svg);txt(svg,L-6,y(v)+4,v+"°","end")}
  const step=hours<=24?3:24;
  const first=new Date(t0);first.setMinutes(0,0,0);if(step===24)first.setHours(0);
  for(let t=first.getTime();t<=now;t+=step*3600e3){if(t<t0)continue;const d=new Date(t);
    txt(svg,x(t),H-6,step===24?d.toLocaleDateString([], {weekday:"short"}):d.toLocaleTimeString([], {hour:"numeric"}))}
  const by=H-B+8;
  for(let i=0;i<pts.length;i++){const p=pts[i],nx=i+1<pts.length?pts[i+1].t:now;if(nx-p.t>15*60e3&&i+1<pts.length)continue;
    const c={heat:"var(--heat)",cool:"var(--cool)",auto:"var(--auto)",dry:"var(--dry)",fan_only:"var(--fan)"}[p.m];
    if(c) el("rect",{x:x(p.t),y:by,width:Math.max(1,x(nx)-x(p.t)),height:bandH,fill:c,opacity:.85},svg)}
  const path=(get,stepped)=>{let d="",prev=null;for(const p of pts){const v=get(p);
    if(v==null||isNaN(v)){prev=null;continue}
    if(!prev||p.t-prev.t>15*60e3){d+=`M${x(p.t)},${y(v)}`}else d+=stepped?`H${x(p.t)}V${y(v)}`:`L${x(p.t)},${y(v)}`;prev=p}return d};
  el("path",{d:path(p=>p.out),fill:"none",stroke:"var(--off)","stroke-width":1.5,opacity:.6},svg);
  el("path",{d:path(p=>p.m==="off"?null:p.sp,true),fill:"none",stroke:"var(--muted)","stroke-width":1.5,"stroke-dasharray":"4 3"},svg);
  el("path",{d:path(p=>p.in),fill:"none",stroke:"var(--ink)","stroke-width":2.2,"stroke-linejoin":"round"},svg);
}
for(const b of $("range").children) b.onclick=()=>{hours=+b.dataset.h;for(const o of $("range").children)o.setAttribute("aria-pressed",o===b);drawChart()};

async function refresh(){try{render(await api("/api/state"))}catch(e){flash("Can't reach the Pi: "+e.message)}}
/* no polling while nobody is looking: a hidden browser tab, or the solar dashboard showing another tab */
const visible=()=>!document.hidden&&(!ROOT.host||ROOT.host.offsetParent!==null);
function redraw(){drawChart();drawBars()}
refresh();redraw();
setInterval(()=>{if(visible())refresh()},4000);setInterval(()=>{if(visible())redraw()},60000);
TOP.addEventListener("show",()=>{refresh();redraw()});   /* sent by the host page when it shows us */
})();
