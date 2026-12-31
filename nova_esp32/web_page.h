#pragma once
// The Safari app. Tip: in Safari tap Share > Add to Home Screen for a full-screen Nova app.
const char PAGE[] PROGMEM = R"HTML(<!doctype html>
<html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=apple-mobile-web-app-capable content=yes>
<meta name=apple-mobile-web-app-status-bar-style content=black-translucent>
<meta name=apple-mobile-web-app-title content=Nova>
<meta name=theme-color content="#0b0d12">
<title>Nova</title>
<style>
:root{--bg:#0b0d12;--card:#151922;--line:#252b38;--text:#e8ecf3;--dim:#8a93a6;--acc:#5eead4;--ink:#04211d}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--text);font:16px -apple-system,system-ui,sans-serif;padding:calc(env(safe-area-inset-top) + 14px) 14px 40px;max-width:560px;margin:auto}
header{display:flex;align-items:center;gap:10px}
h1{font-size:30px;margin:0}
.dot{width:10px;height:10px;border-radius:50%;background:#e5484d;flex:none}.dot.on{background:var(--acc);box-shadow:0 0 10px var(--acc)}
#clock{margin-left:auto;font-size:22px;font-weight:600;font-variant-numeric:tabular-nums}
.sub{color:var(--dim);font-size:14px;margin:4px 0 14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:14px;margin-bottom:12px}
.card h2{font-size:12px;letter-spacing:.1em;text-transform:uppercase;color:var(--dim);margin:0 0 10px;display:flex;justify-content:space-between}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
button{font:inherit;font-size:15px;color:var(--text);background:#1f2531;border:1px solid var(--line);border-radius:12px;padding:11px 6px}
button:active{transform:scale(.97)}
button.on,button.primary{background:var(--acc);color:var(--ink);border-color:var(--acc);font-weight:600}
button:disabled{opacity:.35}
input,select{font:inherit;color:var(--text);background:#0f1218;border:1px solid var(--line);border-radius:12px;padding:11px;width:100%}
.row{display:flex;gap:8px;align-items:center;margin-top:8px}.row>*{flex:1}
.big{font-size:60px;font-weight:700;text-align:center;font-variant-numeric:tabular-nums;margin:4px 0}
.bar{height:6px;background:#0f1218;border-radius:4px;overflow:hidden}.bar div{height:100%;background:var(--acc);width:0;transition:width 1s linear}
.muted{color:var(--dim);font-size:14px}
.item{display:flex;gap:10px;padding:9px 0;border-bottom:1px solid var(--line);align-items:baseline}.item:last-child{border:0}
.item b{font-weight:600}.item .r{margin-left:auto;color:var(--dim);font-size:14px;white-space:nowrap}
.chips{display:flex;gap:6px;margin:10px 0}.chips button{flex:1;padding:8px}
label{display:block;color:var(--dim);font-size:14px;margin:12px 0 5px}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}
.pill{display:inline-block;padding:4px 10px;border-radius:99px;background:#1f2531;font-size:13px;color:var(--dim)}
.pill.on{background:var(--acc);color:var(--ink)}
</style></head><body>
<header><span class=dot id=dot></span><h1>Nova</h1><span id=clock>--:--</span></header>
<div class=sub id=status>Connecting to Nova...</div>

<div class=card><h2>On the screen <span id=showing></span></h2>
 <div class=grid id=screens></div>
 <div class=row><button id=next>Next page &rsaquo;</button><button id=zoom>Radar zoom</button></div>
</div>

<div class=card><h2>Focus <span id=fphase></span></h2>
 <input id=task placeholder="What are you working on?" maxlength=40>
 <div class=chips id=mins></div>
 <div class=big id=ftime>25:00</div>
 <div class=bar><div id=fbar></div></div>
 <div class=row><button class=primary id=fstart>Start</button><button id=fpause>Pause</button><button id=fstop>Stop</button></div>
 <p class=muted id=fstats></p>
</div>

<div class=card><h2>Today <span><button id=summarize style="padding:2px 10px;font-size:12px">&#10024; Summarize</button> <button id=refresh style="padding:2px 10px;font-size:12px">Refresh</button></span></h2><div id=today></div></div>

<div class=card id=musiccard style="display:none"><h2>Music on your iPhone</h2><div id=song></div>
 <div class=grid3><button onclick="post('/api/do',{music:'prev'})">&#9198;</button><button class=primary onclick="post('/api/do',{music:'toggle'})" id=play>&#9199;</button><button onclick="post('/api/do',{music:'next'})">&#9197;</button></div></div>
<div class=card><h2>Planes near the airport</h2><div id=planes class=muted>Open the radar page on Nova to track planes.</div></div>

<div class=card><h2>Message</h2>
 <div class=row style="margin:0"><input id=msg placeholder="Show something on Nova" maxlength=80><button class=primary id=send style="flex:0 0 76px">Show</button></div>
</div>

<div class=card><h2>Nova's mood</h2><div class=grid3 id=moods></div></div>

<div class=card><details><summary><h2 style="margin:0">Settings <span>&#9662;</span></h2></summary>
 <label>Eyes after no touch (minutes, 0 = never)</label><input id=s_idle type=number min=0 max=120 inputmode=numeric>
 <label>Auto-change pages (seconds, 0 = off)</label><input id=s_rotate type=number min=0 max=600 inputmode=numeric>
 <label>Brightness (lower = longer OLED life)</label><input id=s_bright type=range min=1 max=255>
 <label>Night mode: screen off from / to</label>
 <div class=row style="margin:0"><select id=s_night><option value=1>On</option><option value=0>Off</option></select><select id=s_ns></select><select id=s_ne></select></div>
 <label>Focus / break length (minutes)</label>
 <div class=row style="margin:0"><input id=s_fmin type=number min=1 max=180 inputmode=numeric><input id=s_bmin type=number min=1 max=60 inputmode=numeric></div>
 <div class=row><button class=primary id=save>Save settings</button></div>
 <label>Touch sensor test (touch it now)</label>
 <div><span class=pill id=touch>not touched</span> <span class=muted id=taps></span></div>
</details></div>
<p class=muted style="text-align:center">Tip: Share &rsaquo; Add to Home Screen for a Nova app icon.</p>

<script>
const $=id=>document.getElementById(id);
const SCREENS=[['radar','&#9992;&#65039; Radar'],['mail','&#9993;&#65039; Mail'],['phone','&#128241; iPhone'],['music','&#127925; Music'],['clock','&#128339; Clock'],['calendar','&#128197; Plan'],['focus','&#127919; Focus'],['message','&#128172; Note'],['eyes','&#128064; Eyes']];
const MOODS=[['happy','&#128522; Happy'],['love','&#128525; Love'],['surprised','&#128558; Wow'],['tired','&#128554; Tired'],['angry','&#128548; Fired up'],['sleepy','&#128564; Sleepy']];
let S=null,fmin=25,synced=0,loaded=false,fast=0;
const post=(u,d)=>fetch(u,{method:'POST',body:new URLSearchParams(d)}).then(r=>r.json()).then(render).catch(()=>{});
const el=(tag,cls,txt)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(txt!=null)e.textContent=txt;return e};
function buttons(box,list,cb){for(const[k,t]of list){const b=el('button');b.innerHTML=t;b.dataset.k=k;b.onclick=()=>cb(k);$(box).append(b)}}
buttons('screens',SCREENS,k=>post('/api/do',{screen:k}));
buttons('moods',MOODS,k=>post('/api/do',{mood:k}));
for(const m of[15,25,45,60]){const b=el('button',null,m+' min');b.dataset.m=m;b.onclick=()=>{fmin=m;paintMins();tick()};$('mins').append(b)}
const paintMins=()=>{for(const b of $('mins').children)b.classList.toggle('on',+b.dataset.m==fmin)};
for(let h=0;h<24;h++)for(const id of['s_ns','s_ne'])$(id).add(new Option(String(h).padStart(2,'0')+':00',h));
const mmss=s=>String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0');
const dur=s=>s<3600?Math.max(1,Math.round(s/60))+' min':Math.floor(s/3600)+'h '+String(Math.round(s%3600/60)).padStart(2,'0')+'m';
$('next').onclick=()=>post('/api/do',{next:1});
$('zoom').onclick=()=>post('/api/do',{zoom:1});
$('refresh').onclick=()=>post('/api/do',{refresh:1});
$('fstart').onclick=()=>post('/api/do',{focus:'start',min:fmin,task:$('task').value});
$('fpause').onclick=()=>post('/api/do',{focus:'pause'});
$('fstop').onclick=()=>post('/api/do',{focus:'stop'});
$('summarize').onclick=()=>{post('/api/do',{summarize:1});$('summarize').textContent='Summarizing...';setTimeout(()=>$('summarize').innerHTML='&#10024; Summarize',8000)};
$('send').onclick=()=>post('/api/do',{msg:$('msg').value});
$('msg').onkeydown=e=>{if(e.key=='Enter')$('send').click()};
$('save').onclick=()=>{const d={};for(const k of['idle','rotate','bright','night','ns','ne','fmin','bmin'])d[k]=$('s_'+k).value;
 post('/api/settings',d).then(()=>{$('save').textContent='Saved \u2713';setTimeout(()=>$('save').textContent='Save settings',1500)})};
document.querySelector('details').ontoggle=e=>{fast=e.target.open};

function item(box,icon,main,right){const r=el('div','item');r.append(el('span',null,icon),el('b',null,main));if(right)r.append(el('span','r',right));box.append(r)}

function render(s){
 if(!s||!s.focus)return;S=s;synced=Date.now();$('dot').classList.add('on');
 $('clock').textContent=s.time;
 const st=[];if(s.unread)st.push(s.unread+' unread today');if(s.focus.phase!='idle')st.push(s.focus.phase=='focus'?'focusing':'on a break');
 if(s.showing=='eyes'&&s.screen!='eyes')st.push('resting');if(s.night)st.push('night mode');
 $('status').textContent=st.join(' \u00b7 ')||'All quiet';
 $('showing').textContent=s.showing=='off'?'screen off':s.showing;
 for(const b of $('screens').children)b.classList.toggle('on',b.dataset.k==s.screen);
 for(const b of $('moods').children)b.classList.toggle('on',b.dataset.k==s.mood);
 $('zoom').textContent='Radar: '+(s.zoom=='close'?'close-up':'wide');
 const f=s.focus;
 $('fphase').textContent=f.phase=='idle'?'ready':f.paused?'paused':f.phase;
 $('fstart').disabled=f.phase!='idle';$('fpause').disabled=f.phase=='idle';$('fstop').disabled=f.phase=='idle';
 $('fpause').textContent=f.paused?'Resume':'Pause';
 if(f.task&&document.activeElement!=$('task'))$('task').value=f.task;
 $('fstats').textContent='Today: '+f.today+' min focused \u00b7 '+f.sessions+' sessions'+(f.held?' \u00b7 '+f.held+' mail waiting for your break':'');
 const t=$('today');t.replaceChildren();
 if(s.ev)item(t,'\u{1F4C5}',s.ev.title,s.ev.in>0?'in '+dur(s.ev.in):'now');else item(t,'\u{1F4C5}','Nothing planned for 24h');
 for(const m of s.mail){item(t,'\u2709\uFE0F',m.label,m.today+' unread today');
  if(m.sum)item(t,'\u2728',m.sum);for(const x of m.imp||[])item(t,'\u2757',x)}
 const ph=s.phone;
 if(ph.call)item(t,'\u{1F4DE}',ph.call+' calling');
 if(!ph.linked)item(t,'\u{1F4F1}','iPhone not linked','Settings \u203A Bluetooth \u203A Nova');
 else{item(t,'\u{1F4F1}',ph.sum||'iPhone linked',ph.battery!=null?ph.battery+'%':'');for(const x of ph.list)item(t,'\u{1F514}',x)}
 $('musiccard').style.display=ph.song?'':'none';
 if(ph.song){const g=$('song');g.replaceChildren();item(g,ph.playing?'\u25B6\uFE0F':'\u23F8\uFE0F',ph.song,ph.artist)}
 const p=$('planes');
 if(s.planes.length){p.replaceChildren();for(const a of s.planes)item(p,a.sel?'\u25B6':'\u2708\uFE0F',a.flight+' '+(a.route||''),a.alt+' ft \u00b7 '+a.km+' km'+(a.trend?' \u00b7 '+a.trend:''))}
 else p.textContent=s.screen=='radar'?'No planes on the map right now.':'Open the radar page on Nova to track planes.';
 const tp=$('touch');tp.textContent=s.touch?'TOUCHED':'not touched';tp.classList.toggle('on',s.touch);
 $('taps').textContent=s.taps+' taps since start \u00b7 reading '+s.touchVal+' (normal '+s.touchBase+')';
 if(!loaded){for(const k in s.set){const e=$('s_'+k);if(e)e.value=s.set[k]}fmin=s.set.fmin;paintMins();loaded=true}
 tick();
}
function tick(){if(!S)return;const f=S.focus;
 let left=f.phase=='idle'?fmin*60:f.left-(f.paused?0:Math.floor((Date.now()-synced)/1000));left=Math.max(0,left);
 $('ftime').textContent=mmss(left);$('fbar').style.width=f.phase=='idle'?'0':(100*(1-left/f.len))+'%'}
function poll(){fetch('/api/state').then(r=>r.json()).then(render).catch(()=>$('dot').classList.remove('on')).finally(()=>setTimeout(poll,fast?500:3000))}
poll();setInterval(tick,1000);
</script></body></html>)HTML";
