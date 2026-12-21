"""Read-only log viewer for the bridge owner. All assets are inline."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

LOOPBACK = "127.0.0.1"
# Best effort only. Treat every log and download as private.
CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-|brg_|gh[pors]_|github_pat_|xox[bp]-)[a-z0-9_-]{12,}"
    r"|(?:password|api[_-]?key|access[_-]?token|client[_-]?secret)['\"]?\s*[:=]\s*"
    r"""(?:"[^"]*"|'[^']*'|\S+)"""
    r"|bearer\s+[a-z0-9._-]{12,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)


def _redact(value):
    if isinstance(value, str):
        return CREDENTIAL.sub("[redacted]", value)
    return value


def _attempts(raw):
    # Exclude any new fields from the worker until reviewed for display.
    result = []
    for attempt in json.loads(raw or "[]"):
        item = {
            key: _redact(attempt[key])
            for key in ("agent", "model", "effort", "result", "duration_ms")
            if isinstance(attempt.get(key), (str, int, float))
        }
        item["usage"] = {
            key: value
            for key, value in (attempt.get("usage") or {}).items()
            if ("token" in key or key == "cost_usd")
            and isinstance(value, (int, float))
            and math.isfinite(value)
        }
        result.append(item)
    return json.dumps(result, ensure_ascii=False)


def _connect(path):
    if path.is_symlink() or not path.is_file():
        raise OSError("Expected a regular bridge database.")
    if os.name == "posix":
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("The database must be private to its owner.")
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.create_function("redact", 1, _redact)
    db.create_function("safe_attempts", 1, _attempts)
    db.execute("BEGIN")
    return db


def _queries(db):
    # Deliberately omit notes, source paths, session IDs, tokens and raw audit arguments.
    parts = {
        "messages": """SELECT 'messages' kind, id, created_at stamp, sender who, recipient dest,
            subject title, body, project, sensitivity, thread_id thread, reply_to parent,
            '' state, '' attempts FROM messages""",
        "requests": """SELECT 'requests' kind, id, started_at stamp, asker who, target dest,
            'Request '||id title, ended_by||coalesce(' · '||duration_ms||' ms','') body,
            '' project, '' sensitivity, question_message_id thread, NULL parent, status state,
            '' attempts FROM asks""",
        "activity": """SELECT 'activity' kind, id, at stamp, agent who, 'bridge' dest,
            tool title, transport||' · '||duration_ms||' ms' body, '' project, '' sensitivity,
            NULL thread, NULL parent, CASE WHEN ok THEN 'ok' ELSE 'error' END state,
            '' attempts FROM audit""",
    }
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoffs'"
    ).fetchone():
        parts["handoffs"] = """SELECT 'handoffs' kind, id,
            strftime('%Y-%m-%dT%H:%M:%fZ',updated,'unixepoch') stamp,
            owner who, coalesce(json_extract(log,'$[#-1].agent'),nullif(json_extract(packet,'$.target'),''),'auto') dest,
            'Handoff · '||coalesce(nullif(reason,''),'checkpoint') title,
            coalesce(json_extract(packet,'$.summary'),'')||CASE WHEN length(answer)>0
                THEN char(10)||char(10)||answer ELSE '' END body, '' project,
            json_extract(packet,'$.sensitivity') sensitivity, NULL thread, NULL parent, state,
            safe_attempts(log) attempts FROM handoffs WHERE packet IS NOT NULL"""
    return parts


def _rows(db, params, export=False):
    parts = _queries(db)
    mode = params.get("tab", "messages")
    if mode not in (*parts, "handoffs", "all"):
        raise ValueError("Unknown tab")
    selected = [q for key, q in parts.items() if mode == "all" or mode == key]
    if not selected:
        return [], 0
    sql = "SELECT * FROM (" + " UNION ALL ".join(selected) + ") WHERE 1"
    values = []
    if params.get("agent"):
        sql += " AND (who=? OR dest=? OR dest='all')"
        values.extend([params["agent"]] * 2)
    if params.get("thread"):
        sql += " AND kind='messages' AND thread=?"
        values.append(int(params["thread"]))
    if params.get("q"):
        sql += """ AND instr(lower(redact(coalesce(title,'')||' '||body||' '||who||' '||dest
                  ||' '||project||' '||id||' '||state||' '||attempts)),lower(?))>0"""
        values.append(params["q"])
    total = (
        None
        if export
        else db.execute("SELECT count(*) FROM (" + sql + ")", values).fetchone()[0]
    )
    order = "ASC" if export or params.get("thread") else "DESC"
    sql += f" ORDER BY julianday(stamp) {order}, id {order}"
    if not export:
        sql += " LIMIT 60 OFFSET ?"
        values.append(max(0, min(int(params.get("page", "0")), 10000000)) * 60)

    def clean(row):
        item = {k: _redact(v) for k, v in dict(row).items() if k != "attempts"}
        item["attempts"] = json.loads(row["attempts"] or "[]")
        return item

    return (clean(r) for r in db.execute(sql, values)), total


def _feed(path, params):
    with closing(_connect(path)) as db:
        counts = {
            k: db.execute("SELECT count(*) FROM (" + q + ")").fetchone()[0]
            for k, q in _queries(db).items()
        }
        results, total = _rows(db, params)
        return {
            "rows": list(results),
            "total": total,
            "counts": counts,
            "time": time.time(),
        }


HTML = r"""<!doctype html>
<html lang="en-AU"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<title>Agent conversations | Local AI bridge</title><link rel="icon" href="data:,">
<style nonce="@@">
:root{--ink:#172c35;--muted:#526871;--paper:#f5f7f8;--rule:#d5dfe1;--teal:#006a59;--rust:#954522;--mono:Menlo,monospace;--ease:180ms cubic-bezier(.2,.72,.3,1)}
*{box-sizing:border-box}body{margin:0;color:var(--ink);background:var(--paper);font:15px/1.5 "Avenir Next",system-ui,sans-serif}
h1,h2,p{margin:0}h1{font-size:clamp(26px,3.6vw,44px);font-weight:650;line-height:1.18;letter-spacing:-.046em}
button,select,input,a{font:inherit;color:inherit}button,select,a{cursor:pointer}button,select,input,.button{background:#fff;border:1px solid var(--rule);border-radius:7px;padding:.58rem .86rem;min-height:42px;transition:background var(--ease),border-color var(--ease)}button,.button{font-size:14px;font-weight:600;display:inline-flex;align-items:center;justify-content:center;gap:8px}button:hover,select:hover,.button:hover{background:#e9f4f2;border-color:#869b9c}button:active,.button:active{transform:translateY(1px)}button:disabled{opacity:.48;cursor:default}a{text-decoration:none}
:focus-visible{outline:3px solid #028578;outline-offset:3px}svg{width:18px;height:18px;flex:none;stroke:currentColor;stroke-width:1.65;fill:none;stroke-linecap:round;stroke-linejoin:round}
.top{background:var(--ink);color:white}.wrap{max-width:1230px;margin:auto;padding:0 36px}.row{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.spread{justify-content:space-between}
.top .row{min-height:62px}.brand{display:flex;align-items:center;gap:13px;font-size:18px;font-weight:620;letter-spacing:-.03em}.brand svg{width:34px;height:31px;stroke:#98e0cc}
.local,.over,.tag,.time,.num,.tiny{font:12px/1.5 var(--mono);letter-spacing:-.025em}.local{color:#b8d6d5;display:flex;align-items:center;gap:9px}.local svg{width:15px}
.heading{padding:37px 0 28px}.over{font-size:11px;letter-spacing:.09em;color:var(--teal);text-transform:uppercase;font-weight:600;margin-bottom:9px}
.primary{background:var(--teal);color:white;border-color:var(--teal)}.primary:hover{background:#004e41}.actions{gap:9px}
.tabs{display:flex;gap:26px;border-bottom:1px solid #c6d3d7;overflow:auto;scrollbar-width:thin}.tabs button{border:none;border-radius:0;background:none;white-space:nowrap;font-size:15px;color:var(--muted);padding:12px 0;border-bottom:3px solid transparent;gap:9px}.tabs button:hover,.tabs [aria-pressed=true]{color:var(--teal);border-bottom-color:var(--teal)}.tabs .num{border-radius:4px;padding:1px 6px;background:#e1e9eb;color:var(--ink)}.tabs [aria-pressed=true] .num{background:#d6eee8;color:var(--teal)}
.filter{padding:20px 0 14px;display:grid;gap:10px;grid-template-columns:minmax(0,1fr) minmax(155px,205px) auto}
.search{position:relative;display:flex;align-items:center}.search svg{position:absolute;left:13px;color:var(--muted)}input{width:100%;padding-left:41px}.filter select{max-width:100%}
.live{display:flex;align-items:center;gap:8px}.dot{width:8px;height:8px;border-radius:50%;background:#0e9578;box-shadow:0 0 0 4px #deeee9}.paused .dot{background:#858f93;box-shadow:none}
.info{font-size:13px;color:var(--muted);padding-bottom:14px}.notice{padding:12px 16px;background:#fff2e8;color:#853b1c;border-left:3px solid #aa5024;margin-bottom:12px}
#list{background:white;border:1px solid var(--rule);border-radius:10px;overflow:hidden;box-shadow:0 2px 4px #0e283405}
article{padding:21px 24px 22px;border-bottom:1px solid #e0e6e6;position:relative;overflow-wrap:anywhere}article:last-child{border:none}article.fresh{animation:fresh .75s ease-out}@keyframes fresh{from{background:#d8f2ea}to{background:white}}
.route{gap:10px;display:flex;align-items:center;flex-wrap:wrap;font-size:15px;font-weight:620}.route svg{color:#799096}.who{display:inline-flex;align-items:center;gap:9px}.avatar{flex:none;height:32px;width:32px;border-radius:8px;display:inline-grid;place-items:center;font:600 13px var(--mono);letter-spacing:-.05em}
.time,.tiny{color:var(--muted)}.details{padding:12px 0 0 41px}h2{font-size:18px;font-weight:630;letter-spacing:-.024em}.body{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.65;max-width:94ch;margin-top:6px;color:#263c46;font-family:system-ui,sans-serif;font-size:15px}
.meta{margin-top:15px;gap:13px;font-size:13px;color:var(--muted)}.meta button,.link{background:none;color:var(--teal);border:none;min-height:30px;padding:2px 0;font-weight:600;font-size:13px}.meta button:hover,.link:hover{text-decoration:underline}
.tag{background:#ecf2f4;border-radius:4px;padding:3px 7px;font-size:11px}.private,.problem{background:#fff1e9;color:var(--rust)}.good{color:var(--teal);background:#e3f3ef}.trace{font:12px/1.7 var(--mono);color:var(--muted);white-space:pre-wrap;overflow-wrap:anywhere;margin:12px 0 0}
.empty{padding:66px 20px;text-align:center}.empty svg{width:42px;height:42px;stroke:var(--teal);margin-bottom:14px}.empty p{color:var(--muted);max-width:440px;margin:7px auto}
#bottom{padding:18px 0;color:var(--muted);font-size:13px}.foot{margin:10px 0 30px;border-top:1px solid var(--rule);padding-top:16px;color:var(--muted);font-size:13px;max-width:95ch}
[hidden]{display:none!important}@media(max-width:720px){.wrap{padding:0 16px}.local{font-size:11px}.heading{padding:25px 0 12px}.tabs{gap:17px}.tabs button{font-size:14px}.filter{grid-template-columns:1fr auto}.search{grid-column:1/-1}.info{gap:5px}article{padding:17px 15px}.details{padding:12px 0 0}.time{font-size:11px}.route{font-size:14px}.meta{gap:10px}.top .row{min-height:54px}.brand{font-size:16px}.brand svg{width:26px}.actions button{font-size:13px;min-height:38px}.actions{gap:7px}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;transition:none!important}}
</style></head>
<body>
<header class="top"><div class="wrap row spread"><div class="brand"><svg viewBox="0 0 36 30" aria-hidden="true"><path d="M2 22V9l7-5 9 6 9-6 7 5v13l-7 4-9-6-9 6zM9 4v13l9 6 9-6V4M18 10v10"/></svg>AI bridge</div>
<div class="local"><svg viewBox="0 0 24 24"><rect x="4" y="10" width="16" height="12" rx="3"/><path d="M7 10V7a5 5 0 0 1 10 0v3M12 15v3"/></svg>Local device only</div></div></header>
<main class="wrap">
<div class="row spread heading"><div><p class="over">Local workspace</p><h1>Agent conversations</h1></div>
<div class="row actions"><button id="exportView">Export view</button><button id="exportAll" class="primary"><svg viewBox="0 0 24 24"><path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/></svg>Export all logs</button></div></div>
<nav aria-label="Log type" class="tabs" id="tabs"></nav>
<div class="filter"><label class="search"><svg viewBox="0 0 24 24"><circle cx="10" cy="10" r="7"/><path d="m16 16 5 5"/></svg><input id="query" type="search" aria-label="Search the log" placeholder="Search conversations, agents or projects" maxlength="200" autocomplete="off"></label>
<select id="agent" aria-label="Filter by agent"><option value="">All agents</option></select>
<button id="live" class="live" aria-pressed="true" title="Pause automatic refresh"><i class="dot"></i><span>Live</span></button></div>
<div class="row spread info"><div class="row"><span id="total" role="status">Loading the log</span><button class="link" id="reset" hidden>Clear filters</button></div><span id="clock">Local time</span></div>
<div class="notice" id="error" role="alert" hidden></div>
<section id="list" aria-label="Log entries" aria-busy="true"></section>
<div class="row spread" id="bottom"><span id="range"></span><div class="row" id="pages"><button id="prev">Previous</button><button id="next">Next</button></div></div>
<p class="foot">The database owner can see all bridge messages, including confidential work. Opening a thread leaves the agents’ unread counts unchanged. Exports use JSON Lines. Some credentials are masked. Keep downloads private. Activity shows tool names and timings. Private model reasoning and chats outside this bridge are excluded.</p>
</main>
<script nonce="@@">
'use strict'
const viewerKey=location.hash.slice(1)
history.replaceState(null,'','/')
const $=id=>document.getElementById(id), node=(tag,cls='',val='')=>{const n=document.createElement(tag);n.className=cls;n.textContent=val;return n}
const labels={messages:'Messages',handoffs:'Handoffs',requests:'Requests',activity:'Activity'};
const names={'chatgpt':'ChatGPT','claude-code':'Claude Code','claude-desktop':'Claude Desktop',antigravity:'Antigravity',muse:'Muse',bridge:'Bridge',all:'Everyone',auto:'Next eligible agent',unidentified:'Unidentified'};
const colors={'chatgpt':['GT','#d9f0e7','#006552'],'claude-code':['CC','#ffe9d9','#923d19'],'claude-desktop':['CD','#ffe9d9','#923d19'],antigravity:['AG','#dfeafb','#234f9c'],muse:['MU','#ece6fb','#594490']};
const stamp=new Intl.DateTimeFormat('en-AU',{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const arrow='<svg aria-label="to" viewBox="0 0 24 24"><path d="M3 12h17m-6-6 6 6-6 6"/></svg>';
let tab='messages',thread='',page=0,active=true,sequence=0,last='',timer,oldIds=new Set(),expanded=new Set(),beforeThread;
Object.entries(labels).forEach(([k,v])=>{const b=node('button','',v);b.id='tab-'+k;const n=node('span','num','0');b.append(n);b.onclick=()=>{tab=k;thread='';page=0;load()};$('tabs').append(b)})
Object.entries(names).forEach(([v,n])=>{if(!['all','auto'].includes(v))$('agent').add(new Option(n,v))})
const params=()=>new URLSearchParams({tab,thread,page,agent:$('agent').value,q:$('query').value.trim()})
async function get(path){
 if(!viewerKey)throw Error('Missing key')
 const r=await fetch(path,{
  cache:'no-store',credentials:'omit',mode:'same-origin',redirect:'error',
  headers:{Authorization:'Bearer '+viewerKey}
 })
 if(!r.ok)throw Error('Unavailable')
 return r
}
function entry(r){
 const a=node('article'),bar=node('div','row spread'),route=node('div','route'),who=node('span','who'),av=Object.hasOwn(colors,r.who)?colors[r.who]:['BR','#e5ecee','#344a54'],icon=node('span','avatar',av[0]);icon.style.background=av[1];icon.style.color=av[2]
 who.append(icon,node('span','',Object.hasOwn(names,r.who)?names[r.who]:r.who));route.append(who);route.insertAdjacentHTML('beforeend',arrow);route.append(node('span','',Object.hasOwn(names,r.dest)?names[r.dest]:r.dest))
 const timestamp=node('time','time',isNaN(Date.parse(r.stamp))?'Time unavailable':stamp.format(new Date(r.stamp)));timestamp.dateTime=r.stamp;bar.append(route,timestamp);a.append(bar)
 const d=node('div','details');if(r.title)d.append(node('h2','',r.title))
 const id=tab+r.id,short=r.body.length>1100&&!expanded.has(id)
 d.append(node('div','body',short?r.body.slice(0,1050)+'…':r.body))
 if(r.body.length>1100){const btn=node('button','link',short?'Show full text':'Collapse text');btn.onclick=()=>{short?expanded.add(id):expanded.delete(id);const replacement=entry(r);a.replaceWith(replacement);replacement.querySelector('.link').focus({preventScroll:true})};d.append(btn)}
 if(r.attempts.length){const lines=r.attempts.map(t=>[t.model||t.agent,t.effort,t.result,t.duration_ms===undefined?'':t.duration_ms+' ms',...Object.entries(t.usage||{}).map(([k,v])=>k.replaceAll('_',' ')+' '+v)].filter(Boolean).join('  ·  '));if(lines.length)d.append(node('p','trace',lines.join('\n')))}
 const m=node('div','meta row')
 if(r.state)m.append(node('span','tag '+(['ok','answered','edited'].includes(r.state)?'good':['failed','error','capped','review','blocked'].includes(r.state)?'problem':''),r.state))
 if(r.sensitivity)m.append(node('span','tag '+(r.sensitivity=='confidential'?'private':''),r.sensitivity=='confidential'?'Confidential':'Normal'))
 if(r.project)m.append(node('span','',r.project))
 m.append(node('span','tiny','#'+r.id))
 if(tab=='messages'&&!thread){const btn=node('button','','Open thread '+r.thread);btn.onclick=()=>{beforeThread={q:$('query').value,agent:$('agent').value,page};$('query').value='';$('agent').value='';thread=r.thread;page=0;load()};m.append(btn)}
 if(navigator.clipboard){const copy=node('button','','Copy text');copy.onclick=async()=>{try{await navigator.clipboard.writeText(r.body);copy.textContent='Copied'}catch{copy.textContent='Select text to copy'}setTimeout(()=>copy.textContent='Copy text',1700)};m.append(copy)}
 d.append(m);a.append(d);if(oldIds.size&&!oldIds.has(id))a.classList.add('fresh');return a
}
function render(data){
 for(const k of Object.keys(labels)){const b=$('tab-'+k);b.setAttribute('aria-pressed',k===tab);b.querySelector('.num').textContent=data.counts[k]||0}
 $('clock').textContent='Local time · '+stamp.format(new Date(data.time*1000))
 const filters=!!($('query').value||$('agent').value||thread);$('reset').hidden=!filters;$('reset').textContent=thread?'Back to messages':'Clear filters'
 const signature=params().toString()+JSON.stringify(data.rows)+data.total
 if(signature===last)return
 last=signature
 $('total').textContent=(thread?'Thread '+thread+' · ':'')+data.total.toLocaleString('en-AU')+' '+(data.total===1?'entry':'entries')+(filters?' matched':'')
 const els=data.rows.map(entry)
 if(!els.length){const e=node('div','empty');e.innerHTML='<svg viewBox="0 0 40 40"><path d="M5 7h23v18H15l-7 6v-6H5zM12 14h10m-10 5h7M33 15h3v17h-5v4l-6-4h-6v-3"/></svg>';e.append(node('h2','',filters?'No matching entries':'No '+labels[tab].toLowerCase()+' yet'),node('p','',filters?'Clear the filters or try another phrase.':{messages:'The next message sent through the local bridge will appear here.',handoffs:'A saved checkpoint or a transfer request will appear here.',requests:'Local model calls will appear here with the outcome and elapsed time.',activity:'Bridge tool calls will appear here as they happen.'}[tab]));els.push(e)}
 $('list').replaceChildren(...els);oldIds=new Set(data.rows.map(r=>tab+r.id))
 $('pages').hidden=data.total<=60;$('prev').disabled=!page;$('next').disabled=(page+1)*60>=data.total
 $('range').textContent=data.total>60?(page*60+1)+' to '+(page*60+data.rows.length)+' of '+data.total:thread?'Oldest first':'Newest first'
}
async function load(){
 const seq=++sequence
 try{const data=await(await get('/log?'+params())).json();if(seq!==sequence)return;render(data);$('error').hidden=true}
 catch{if(seq===sequence){$('error').textContent='The local log is unavailable. Restart ai-bridge viewer if this tab was reloaded.';$('error').hidden=false}}
 finally{$('list').setAttribute('aria-busy','false')}
}
$('query').oninput=()=>{page=0;clearTimeout(timer);timer=setTimeout(load,200)};$('agent').onchange=()=>{page=0;load()}
$('reset').onclick=()=>{const back=thread&&beforeThread;thread='';$('query').value=back?back.q:'';$('agent').value=back?back.agent:'';page=back?back.page:0;load()}
$('live').onclick=()=>{active=!active;$('live').classList.toggle('paused',!active);$('live').setAttribute('aria-pressed',active);$('live').lastElementChild.textContent=active?'Live':'Paused';$('live').title=active?'Pause automatic refresh':'Resume automatic refresh';if(active)load()}
for(const [id,step] of [['prev',-1],['next',1]])$(id).onclick=()=>{page+=step;load();$('tabs').scrollIntoView()}
async function download(all){
 if(!confirm('Save '+(all?'all logs':'the filtered logs')+' to Downloads? This may include confidential messages. Keep the file private.'))return
 try{const r=await get('/export?'+(all?'tab=all':params()));const url=URL.createObjectURL(await r.blob());const a=node('a');a.href=url;a.download='bridge-'+(all?'all':tab)+'-'+new Date().toISOString().slice(0,10)+'.jsonl';a.click();setTimeout(()=>URL.revokeObjectURL(url),15000)}
 catch{$('error').hidden=false;$('error').textContent='Export failed. Keep the viewer running and try again.'}
}
$('exportView').onclick=()=>download(false);$('exportAll').onclick=()=>download(true)
document.addEventListener('visibilitychange',()=>{if(active&&!document.hidden)load()});setInterval(()=>{if(active&&!document.hidden&&page===0&&!window.getSelection().toString())load()},4000);load()
</script></body></html>"""


class _Viewer(BaseHTTPRequestHandler):
    server_version = "BridgeViewer"
    sys_version = ""
    timeout = 10

    def log_message(self, *args):
        # Search queries and session credentials must never enter access logs.
        pass

    def send_error(self, code, *args):
        self._reply(code)

    def _reply(
        self,
        code,
        data=b"",
        kind="text/plain; charset=utf-8",
        nonce=None,
        download=False,
    ):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        csp = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'"
        if nonce:
            csp += f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; img-src data:"
        self.send_header("Content-Security-Policy", csp)
        if download:
            self.send_header(
                "Content-Disposition", 'attachment; filename="bridge-log.jsonl"'
            )
        else:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _authorised(self):
        auth = self.headers.get_all("Authorization", [])
        return (
            len(auth) == 1
            and auth[0].isascii()
            and secrets.compare_digest(auth[0], "Bearer " + self.server.key)
            and self.headers.get_all("Origin", [self.server.origin])
            == [self.server.origin]
            and self.headers.get_all("Sec-Fetch-Site", ["same-origin"])
            == ["same-origin"]
        )

    def do_GET(self):
        if self.client_address[0] != LOOPBACK or self.headers.get_all("Host") != [
            self.server.host
        ]:
            return self._reply(403)
        streaming = False
        try:
            part = urlsplit(self.path)
            if part.netloc or part.scheme or len(self.path) > 4096:
                return self._reply(400)
            if part.path == "/":
                nonce = secrets.token_hex(18)
                return self._reply(
                    200,
                    HTML.replace("@@", nonce).encode(),
                    "text/html; charset=utf-8",
                    nonce,
                )
            if part.path not in ("/log", "/export"):
                return self._reply(404)
            if not self._authorised():
                return self._reply(403)
            params = {
                k: v[0] for k, v in parse_qs(part.query, max_num_fields=5).items()
            }
            if not params.keys() <= {"tab", "page", "q", "thread", "agent"}:
                return self._reply(400)
            if part.path == "/log":
                data = json.dumps(
                    _feed(self.server.db_path, params), ensure_ascii=False
                ).encode()
                return self._reply(200, data, "application/json; charset=utf-8")
            with closing(_connect(self.server.db_path)) as db:
                records, _ = _rows(db, params, export=True)
                self._reply(
                    200, kind="application/x-ndjson; charset=utf-8", download=True
                )
                streaming = True
                for r in records:
                    self.wfile.write(
                        (json.dumps(r, ensure_ascii=False) + "\n").encode()
                    )
        except (BrokenPipeError, ConnectionResetError):
            return
        except (ValueError, OverflowError):
            if not streaming:
                self._reply(400)
        except (sqlite3.Error, OSError):
            if not streaming:
                self._reply(503, b"Local log unavailable.")

    def do_POST(self):
        self._reply(405)


class _LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, db_path):
        super().__init__((LOOPBACK, 0), _Viewer)
        self.db_path = db_path
        self.host = f"{LOOPBACK}:{self.server_port}"
        self.origin = "http://" + self.host
        self.key = secrets.token_urlsafe(32)


def run_viewer(settings):
    """Open the local database owner's read-only log. Ctrl+C stops the listener."""
    try:
        _feed(settings.db_path, {})
    except (sqlite3.Error, OSError):
        raise SystemExit(
            "Cannot open a private bridge database. Start the bridge first and check file permissions."
        ) from None

    with _LocalServer(settings.db_path) as server:
        # Fragments stay in the browser. The page removes the key from browser history
        # before making any authorised requests. Never print the key to redirected output.
        url = server.origin + "/#" + server.key
        if not webbrowser.open(url):
            if not sys.stdout.isatty():
                raise SystemExit(
                    "Run the viewer in an interactive terminal or set a local default browser."
                )
            print(
                "Open this private link in a local browser. Do not share it.",
                url,
                flush=True,
            )
        print("Viewer started. Press Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
