#!/usr/bin/env python3
"""Read-only local GitHub Actions runner monitor for macOS (Python 3.10+)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path.home()
EVENT = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*Z:\s*(?:Running job:\s*(.*)|Job (.*?) completed with result:\s*(\w+)|Listening for Jobs)', re.I)


def command(*args, timeout=8):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.stdout if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def read_plist(path):
    try:
        with path.open('rb') as f:
            return plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def discover(extra):
    found = {}
    def add(root, info=None):
        root = root.expanduser().resolve()
        if (root / '.runner').is_file():
            found.setdefault(root, {}).update(info or {})
    for directory in (HOME/'Library/LaunchAgents', Path('/Library/LaunchAgents'), Path('/Library/LaunchDaemons')):
        for path in directory.glob('actions.runner.*.plist'):
            p = read_plist(path)
            root = p.get('WorkingDirectory')
            if not root:
                args = p.get('ProgramArguments', [])
                root = next((str(Path(a).parent) for a in args if a.endswith('/runsvc.sh')), None)
            if root:
                add(Path(root), {'label': p.get('Label', path.stem), 'stdout': p.get('StandardOutPath'),
                                 'system': directory.name == 'LaunchDaemons'})
    # Common personal installations; --root adds arbitrary locations.
    for pattern in ('actions-runner*', 'github-runners/*', 'runners/*', 'actions-runners/*', 'actions-runner*/*'):
        for root in HOME.glob(pattern):
            add(root)
    for root in extra:
        add(root)
        if root.is_dir():
            for marker in root.glob('*/.runner'):
                add(marker.parent)
    return found


def process_table():
    rows = {}
    output = command('/bin/ps', '-axo', 'pid=,ppid=,%cpu=,rss=,command=')
    if output is None:
        return None
    for line in output.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) != 5:
            continue
        try:
            pid, parent = map(int, parts[:2])
            rows[pid] = (parent, float(parts[2]), int(parts[3]), parts[4])
        except ValueError:
            continue
    return rows


def service_pid(info):
    label = info.get('label')
    if not label:
        return None
    domains = ['system'] if info.get('system') else [f'gui/{os.getuid()}', f'user/{os.getuid()}']
    for domain in domains:
        output = command('/bin/launchctl', 'print', f'{domain}/{label}', timeout=3)
        if output is not None:
            match = re.search(r'^\s*pid = (\d+)\s*$', output, re.M)
            return int(match.group(1)) if match else None
    return None


def descendants(rows, roots):
    ids = set(roots) & rows.keys()
    while True:
        more = {pid for pid, (parent, *_rest) in rows.items() if parent in ids}
        if more <= ids:
            return ids
        ids.update(more)


def runner_processes(root, info, rows):
    roots = set()
    pid = service_pid(info)
    if pid:
        roots.add(pid)
    for pid, (_parent, _cpu, _rss, cmd) in rows.items():
        # Match the runner executable itself, not arbitrary command arguments.
        if cmd.startswith((str(root/'bin/Runner.Listener')+' ', str(root/'bin/Runner.Worker')+' ')):
            roots.add(pid)
        elif cmd in (str(root/'bin/Runner.Listener'), str(root/'bin/Runner.Worker')):
            roots.add(pid)
        elif re.match(r'^(?:\./)?(?:bin/)?Runner\.Listener(?:\s|$)', cmd):
            cwd = command('/usr/sbin/lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn', timeout=2)
            if cwd and any(line == 'n'+str(root) or line == 'n'+str(root/'bin') for line in cwd.splitlines()):
                roots.add(pid)
    ids = descendants(rows, roots)
    listener = any(re.search(r'(?:^|/)Runner\.Listener(?:\s|$)', rows[p][3]) for p in ids)
    worker = any(re.search(r'(?:^|/)Runner\.Worker(?:\s|$)', rows[p][3]) for p in ids)
    return listener, worker, round(sum(rows[p][1] for p in ids), 1), round(sum(rows[p][2] for p in ids)/1024), len(ids)


def tail(path, limit=1024*1024):
    try:
        with path.open('rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell()-limit))
            return f.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


def events(root, info):
    paths = []
    if info.get('stdout'):
        paths.append(Path(info['stdout']))
    # Standard macOS service output location, or a manually configured log.
    if info.get('label'):
        paths.append(HOME/'Library/Logs'/info['label']/'stdout.log')
    active = None
    history = []
    seen = set()
    matches = []
    for path in dict.fromkeys(paths):
        for m in EVENT.finditer(tail(path)):
            entry = m.groups()
            if entry not in seen:
                seen.add(entry)
                matches.append(entry)
    for stamp, start, done, result in sorted(matches, key=lambda x:x[0]):
        when = dt.datetime.fromisoformat(stamp).replace(tzinfo=dt.timezone.utc).timestamp()
        if start is not None:
            active = {'name': start.strip(), 'started': when}
        elif done is not None:
            history.append({'name': done.strip(), 'result': result, 'finished': when,
                            'duration': round(when-active['started']) if active and active['name']==done.strip() else None})
            active = None
        else:
            active = None
    return active, history[-30:][::-1]


def gh_data(config, cache, gh):
    url = urlsplit(str(config.get('gitHubUrl', '')))
    scope = url.path.strip('/').split('/')
    if not gh or url.hostname != 'github.com' or len(scope) not in (1,2) or not all(re.fullmatch(r'[A-Za-z0-9_.-]+', p) for p in scope):
        return {}
    base = 'repos/'+'/'.join(scope) if len(scope)==2 else 'orgs/'+scope[0]
    rid = str(config.get('agentId', ''))
    if not rid.isdigit():
        return {}
    def get(endpoint):
        if endpoint not in cache:
            output = command(gh, 'api', '--hostname', 'github.com', endpoint, timeout=12)
            try:
                cache[endpoint] = json.loads(output) if output else None
            except ValueError:
                cache[endpoint] = None
        return cache[endpoint]
    runner = get(f'{base}/actions/runners/{rid}')
    out = {'github': 'Unavailable (check gh login / runner permissions)'}
    if isinstance(runner, dict):
        out['github'] = ('Active' if runner.get('busy') else 'Idle') if runner.get('status')=='online' else 'Offline'
    if len(scope)==2:
        queue = get(f'{base}/actions/runs?status=queued&per_page=1')
        out['queued'] = queue.get('total_count') if isinstance(queue, dict) else None
    return out


class Monitor:
    def __init__(self, args):
        self.args = args
        self.gh = (shutil.which('gh') or ('/opt/homebrew/bin/gh' if Path('/opt/homebrew/bin/gh').is_file() else None)) if args.github else None
        self.snapshot = {'runners': [], 'updated': None, 'message': 'Collecting runner information…'}
        self.api = {}
        self.stop = threading.Event()

    def local_loop(self):
        while not self.stop.is_set():
            try:
                rows = process_table()
                runners = []
                for root, info in sorted(discover(self.args.root).items(), key=lambda x:str(x[0])):
                    config = read_json(root/'.runner')
                    listener, worker, cpu, ram, count = runner_processes(root, info, rows or {})
                    active, history = events(root, info)
                    status = 'Unknown' if rows is None else 'Active' if worker else 'Listening' if listener else 'Stopped'
                    remote = self.api.get(str(root), {})
                    # A worker process is stronger evidence than a stale log entry.
                    runners.append({'name': config.get('agentName', root.name), 'scope': config.get('gitHubUrl', 'Unknown'),
                                    'path': str(root), 'service': info.get('label') or 'Manual / unregistered service',
                                    'status': status, 'cpu': cpu if rows is not None else None, 'ram': ram if rows is not None else None,
                                    'processes': count, 'job': active if worker else None, 'history': history, **remote})
                self.snapshot = {'runners': runners, 'updated': time.time(), 'host': socket.gethostname(), 'cores': os.cpu_count() or 1,
                                 'message': '' if runners else 'No configured runners found. Use --root to specify a runner directory or its parent.',
                                 'github_enabled': bool(self.gh), 'github_requested': self.args.github}
            except Exception as exc:
                self.snapshot = {**self.snapshot, 'message': f'Collection error: {type(exc).__name__}'}
            self.stop.wait(self.args.interval)

    def api_loop(self):
        while not self.stop.is_set():
            cache = {}
            new = {}
            for root in discover(self.args.root):
                if self.stop.is_set():
                    break
                try:
                    data = gh_data(read_json(root/'.runner'), cache, self.gh)
                    new[str(root)] = {**data, 'github_updated': time.time()}
                except Exception:
                    new[str(root)] = {'github': 'Unavailable', 'github_updated': time.time()}
            self.api = new
            self.stop.wait(60)


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Actions Runner Monitor</title><style>
:root{color-scheme:dark;--bg:#10151c;--panel:#181f29;--line:#303b49;--text:#e7edf5;--muted:#99a8bb;--blue:#70aafa;--green:#49d59a;--yellow:#f2c36a;--red:#ff8585}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px -apple-system,BlinkMacSystemFont,system-ui,sans-serif}main{max-width:1400px;margin:auto;padding:30px 24px}header{display:flex;justify-content:space-between;align-items:end;gap:20px;flex-wrap:wrap;margin-bottom:24px}h1{font-size:29px;margin:0 0 7px;letter-spacing:-.8px}h2{font-size:18px;margin:0;overflow-wrap:anywhere}h3{font-size:13px;color:var(--muted);margin:20px 0 10px;text-transform:uppercase;letter-spacing:.05em}.muted,small{color:var(--muted)}.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:12px;margin:18px 0 24px}.tile,.runner{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:17px}.big{font-size:30px;font-weight:650;font-variant-numeric:tabular-nums;margin-top:7px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,390px),1fr));gap:15px}.top,.line{display:flex;justify-content:space-between;gap:12px;align-items:center}.status{font-size:12px;font-weight:700;border:1px solid currentColor;padding:4px 9px;border-radius:20px;white-space:nowrap}.Active,.Succeeded{color:var(--green)}.Listening,.Idle{color:var(--blue)}.Stopped,.Offline,.Failed{color:var(--red)}.Unknown,.Canceled,.Cancelled{color:var(--yellow)}.scope,.path{overflow-wrap:anywhere;margin-top:7px}.path{font-size:12px;color:var(--muted)}.bar{height:7px;border-radius:9px;background:#303b49;overflow:hidden;margin:8px 0 14px}.fill{background:var(--blue);height:100%;border-radius:9px}.job{padding:12px;background:#111922;border-radius:8px;overflow-wrap:anywhere}.history{margin-top:5px;max-height:250px;overflow:auto}.entry{display:grid;grid-template-columns:1fr auto;gap:5px 12px;padding:9px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.entry:last-child{border:0}.entry small{grid-column:1/-1}.foot{margin-top:20px;color:var(--muted);line-height:1.55}a{color:var(--blue)}.warning{color:var(--yellow);margin:12px 0}button{background:var(--panel);border:1px solid var(--line);border-radius:8px;color:var(--text);padding:8px 12px;cursor:pointer}button:hover{border-color:var(--blue)}
</style></head><body><main><header><div><h1>Actions Runner Monitor</h1><div class="muted" id="host">Local macOS runner dashboard</div></div><div><button id="pause">Pause refresh</button> <small id="updated">Connecting…</small></div></header><section id="summary" class="summary"></section><div id="message" class="warning"></div><section id="runners" class="grid"></section><div class="foot">Local status is based on runner listener/worker processes; “Listening” does not guarantee GitHub connectivity. CPU is summed process CPU (% of one core); RAM is summed RSS and may include shared pages. History comes from the recent service stdout log, not all GitHub runs. GitHub queue counts, when enabled, are repository-wide queued workflows, not jobs assigned to this runner. Read-only · localhost only.</div></main><script>
const $=id=>document.getElementById(id);const node=(tag,text,cls)=>{let e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e};const add=(p,tag,t,c)=>{let e=node(tag,t,c);p.append(e);return e};const fmt=n=>n==null?'—':Number(n).toLocaleString();const clock=t=>t?new Date(t*1000).toLocaleString():'—';const duration=s=>{if(s==null)return '—';s=Math.max(0,Math.floor(s));return `${Math.floor(s/3600)?Math.floor(s/3600)+'h ':''}${Math.floor(s%3600/60)}m ${s%60}s`};let paused=false,working=false; $('pause').onclick=()=>{paused=!paused;$('pause').textContent=paused?'Resume refresh':'Pause refresh';if(!paused)refresh()};
function render(d){let rs=d.runners||[];$('host').textContent=`${d.host||'Mac'} · ${d.cores||'—'} logical cores · ${d.github_enabled?'GitHub API enabled':'Local monitoring'}`;$('updated').textContent='Updated '+clock(d.updated);$('message').textContent=d.message||(d.github_requested&&!d.github_enabled?'GitHub CLI not found. Local monitoring remains available.':'');let sum=$('summary');sum.replaceChildren();for(let [label,v] of [['Runners',rs.length],['Active',rs.filter(x=>x.status==='Active').length],['Listening',rs.filter(x=>x.status==='Listening').length],['Stopped',rs.filter(x=>x.status==='Stopped').length],['CPU (core %)',rs.some(x=>x.cpu==null)?'—':fmt(rs.reduce((a,x)=>a+(x.cpu||0),0).toFixed(1))],['Runner RSS',fmt(rs.reduce((a,x)=>a+(x.ram||0),0))+' MB']]){let e=add(sum,'div',undefined,'tile');add(e,'div',label,'muted');add(e,'div',v,'big')}let parent=$('runners');let scroll=new Map([...parent.querySelectorAll('.history')].map(e=>[e.dataset.path,e.scrollTop]));parent.replaceChildren();for(let r of rs){let e=add(parent,'article',undefined,'runner'),top=add(e,'div',undefined,'top');add(top,'h2',r.name);add(top,'span',r.status,'status '+r.status);add(e,'div',r.scope,'scope');add(e,'div',r.path,'path');add(e,'div',r.service,'path');add(e,'h3','Local workload');let l=add(e,'div',undefined,'line');add(l,'span','CPU');add(l,'strong',fmt(r.cpu)+'%');let bar=add(e,'div',undefined,'bar');add(bar,'div',undefined,'fill').style.width=Math.min(100,(r.cpu||0)/(d.cores||1))+'%';l=add(e,'div',undefined,'line');add(l,'span','Memory (RSS)');add(l,'strong',fmt(r.ram)+' MB');l=add(e,'div',undefined,'line');add(l,'span','Processes');add(l,'strong',fmt(r.processes));if(r.github!==undefined){add(e,'h3','GitHub status');l=add(e,'div',undefined,'line');add(l,'span',r.github,' '+r.github);add(l,'small',clock(r.github_updated));if(r.queued!==undefined)add(e,'div','Queued repository workflows: '+fmt(r.queued),'path')}add(e,'h3','Current job');let job=add(e,'div',undefined,'job');add(job,'strong',r.job?r.job.name:r.status==='Active'?'Worker active · job name unavailable':'No active worker');if(r.job)add(job,'div',duration(Date.now()/1000-r.job.started)+' elapsed','path');add(e,'h3','Recent completed jobs');let h=add(e,'div',undefined,'history');h.dataset.path=r.path;if(!r.history.length)add(h,'div','No recent completion events in service logs.','muted');for(let j of r.history){let z=add(h,'div',undefined,'entry');add(z,'strong',j.name);add(z,'span',j.result,j.result);add(z,'small',clock(j.finished)+' · '+duration(j.duration))}h.scrollTop=scroll.get(r.path)||0}}
async function refresh(){if(paused||working)return;working=true;try{let r=await fetch('/api/status',{cache:'no-store'});if(!r.ok)throw Error('HTTP '+r.status);render(await r.json())}catch(e){$('message').textContent='Monitor connection unavailable: '+e.message}finally{working=false}}refresh();setInterval(refresh,2000);
</script></body></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=lambda s: Path(s).expanduser(), action='append', default=[], help='Additional runner installation or parent directory (repeatable)')
    parser.add_argument('--port', type=int, default=8768, help='Local dashboard port (default: 8768)')
    parser.add_argument('--interval', type=float, default=3, help='Local sample interval in seconds (default: 3)')
    parser.add_argument('--github', action='store_true', help='Optional read-only GitHub API via an authenticated gh CLI')
    parser.add_argument('--no-browser', action='store_true', help='Do not automatically open the dashboard')
    args = parser.parse_args()
    if args.interval < 1 or not 1 <= args.port <= 65535:
        parser.error('interval must be at least 1; port must be 1–65535')
    monitor = Monitor(args)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get('Host') != f'127.0.0.1:{args.port}':
                self.send_error(403); return
            if self.path == '/':
                body, content_type = HTML.encode(), 'text/html; charset=utf-8'
            elif self.path == '/api/status':
                body, content_type = json.dumps(monitor.snapshot).encode(), 'application/json'
            else:
                self.send_error(404); return
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_args):
            pass
    try:
        server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    except OSError as exc:
        parser.exit(1, f'Cannot start dashboard: {exc}. Try --port 8769.\n')
    threading.Thread(target=monitor.local_loop, daemon=True).start()
    if monitor.gh:
        threading.Thread(target=monitor.api_loop, daemon=True).start()
    url = f'http://127.0.0.1:{args.port}/'
    print(f'Runner monitor: {url}\nPress Control+C to stop. Runners are not affected.', flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop.set()
        server.server_close()


if __name__ == '__main__':
    main()
