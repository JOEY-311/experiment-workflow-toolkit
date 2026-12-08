"""Read-only NVIDIA/experiment dashboard. Python stdlib only; no CUDA context."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import signal
import secrets
import uuid
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from experiments import load_profiles, read_profile, within, validate_profiles

SERVICE = 'experiment_gpu_monitor'
ROOT = Path(__file__).resolve().parent
DIRECT = build_opener(ProxyHandler({}))
ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.js': ('app.js', 'application/javascript; charset=utf-8'),
          '/app.css': ('app.css', 'text/css; charset=utf-8')}


def fingerprint():
    h = hashlib.sha256()
    for name in ['gpu_monitor.py', 'experiments.py', 'index.html', 'app.js', 'app.css']:
        h.update((ROOT/name).read_bytes())
    return h.hexdigest()


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {} if default is None else default


def atomic(path, value):
    path = Path(path)
    tmp = path.with_name(path.name+'.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False)+'\n')
    tmp.replace(path)


def number(value):
    try:
        result = float(value)
        return result if result == result and abs(result) != float('inf') else None
    except (TypeError, ValueError):
        return None


def query(fields, kind='gpu'):
    output = subprocess.run(['nvidia-smi', '--query-'+kind+'='+fields, '--format=csv,noheader,nounits'],
                            capture_output=True, text=True, timeout=8)
    if output.returncode:
        raise RuntimeError(output.stderr.strip()[:400] or 'nvidia-smi query failed')
    return [[s.strip() for s in row] for row in csv.reader(io.StringIO(output.stdout)) if row]


def read_gpus():
    keys = ['index', 'uuid', 'name', 'total_mib', 'used_mib', 'free_mib', 'util_pct', 'temp_c', 'power_w', 'power_limit_w']
    rows = query('index,uuid,name,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu,power.draw,power.limit')
    result = []
    for row in rows:
        if len(row) != len(keys):
            raise ValueError('Unexpected NVIDIA GPU row')
        value = dict(zip(keys, row))
        for key in keys:
            if key not in ['uuid', 'name']:
                value[key] = number(value[key])
        if value['index'] is None:
            raise ValueError('Missing GPU index')
        value['index'] = int(value['index'])
        result.append(value)
    if not result:
        raise ValueError('No GPU telemetry returned')
    return sorted(result, key=lambda g: g['index'])


def read_processes():
    rows = query('gpu_uuid,pid,process_name,used_gpu_memory', 'compute-apps')
    result = []
    for row in rows:
        if len(row) == 4 and number(row[1]) is not None:
            result.append({'gpu_uuid': row[0], 'pid': int(row[1]),
                           'name': Path(row[2]).name, 'used_mib': number(row[3])})
    return result


def process_alive(job):
    try:
        proc = Path('/proc')/str(int(job['pid']))
        stat = (proc/'stat').read_text().rsplit(')', 1)[1].strip().split()[0]
        command = (proc/'cmdline').read_bytes().split(b'\0')
        run = str(Path(job['run_dir']).resolve()).encode()
        return proc.stat().st_uid == os.getuid() and stat != 'Z' and run in command
    except (OSError, ValueError, KeyError):
        return False


def read_experiment(run):
    run = Path(run)
    manifest = read_json(run/'manifest.json')
    state = read_json(run/'status.json')
    supervisor = read_json(run/'supervisor.json')
    streams, workers, errors = [], [], []
    for job in manifest.get('jobs', []):
        folder = within(run/'jobs'/job['id'], run)
        progress = read_json(folder/'work/progress.json')
        done = (folder/'result.json').is_file()
        complete = progress.get('completed_episodes', 0)
        if done:
            complete = job['episodes']
        error = read_json(folder/'error.json')
        if error:
            errors.append({'stream': job['id'], 'message': error.get('error', '').strip().splitlines()[-1:]})
        streams.append({'id': job['id'], 'method': job['method'], 'condition': job['condition'],
                        'complete': complete, 'planned': job['episodes'], 'finished': done,
                        'error': bool(error), 'updated_utc': progress.get('updated_utc')})
    for path in run.glob('worker_*_job.json'):
        value = read_json(path)
        if value and process_alive(value):
            progress = read_json(run/('worker_%s_progress.json' % value.get('worker_id')))
            workers.append({'id': str(value['worker_id']), 'pid': value['pid'], 'gpu': value['physical_gpu'],
                            'stream': progress.get('current_stream'), 'state': progress.get('status', 'loading'),
                            'updated_utc': progress.get('updated_utc'), 'chunk_episodes': value.get('chunk_episodes')})
    recovery = run/'resource_recovery'
    oom_events = len(list(recovery.glob('oom_*.json')))
    return {'run_dir': str(run), 'run_name': run.name, 'phase': manifest.get('phase', state.get('phase')),
            'state': state.get('status', 'not_found' if not manifest else 'unknown'),
            'state_updated_utc': state.get('updated_utc', state.get('completed_utc', state.get('started_utc'))),
            'supervisor_alive': process_alive(supervisor) if supervisor else False,
            'max_mpc_rounds': manifest.get('planning', {}).get('max_iter'), 'recovery': state.get('recovery', False),
            'complete': sum(s['complete'] for s in streams), 'planned': manifest.get('new_episodes', 0),
            'streams_complete': sum(s['finished'] for s in streams), 'streams_planned': len(streams),
            'streams': streams, 'workers': sorted(workers, key=lambda w: (w['gpu'], w['id'])),
            'errors': errors, 'error': state.get('error'), 'recovery_oom_events': oom_events,
            'analysis_ready': (run/'analysis/summary.json').exists()}


class Collector:
    def __init__(self, run, interval=5, config=None, allowed_root=None):
        self.run, self.interval = run, interval
        self.config, self.allowed_root = config, allowed_root
        self.profile_specs = []
        self.lock = threading.Lock()
        self.history = deque(maxlen=max(2, int(3600/interval)))
        self.session = str(time.time_ns())
        self.current = {'session': self.session, 'collected_ms': None, 'gpu_collected_ms': None,
                        'gpus': [], 'processes': [], 'experiment': {}, 'warnings': [], 'gpu_stale': True}
        self.stop = threading.Event()

    def read_experiments(self):
        warning = None
        if not self.config:
            experiments = {'default': read_experiment(self.run)} if self.run else {}
            return experiments, [], warning
        try:
            self.profile_specs = load_profiles(self.config, self.allowed_root)
        except Exception as exc:
            warning = '监控配置读取失败（暂用上次配置）：'+str(exc)
        experiments, profiles = {}, []
        for spec in self.profile_specs:
            profiles.append({k: spec[k] for k in ('id', 'name', 'run_dir', 'adapter', 'revision')})
            try:
                experiments[spec['id']] = read_profile(spec, read_experiment)
            except Exception as exc:
                experiments[spec['id']] = dict(state='read_error', error=str(exc),
                    complete=None, planned=None, supervisor_alive=None,
                    profile_id=spec['id'], profile_revision=spec['revision'],
                    run_name=spec['name'], run_dir=spec['run_dir'], unit=spec['unit'])
        return experiments, profiles, warning

    def collect(self):
        with self.lock:
            value = dict(self.current)
        value.update(collected_ms=int(time.time()*1000), warnings=[], gpu_stale=False, processes_stale=False)
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {key: pool.submit(func) for key, func in [('gpus', read_gpus), ('processes', read_processes),
                       ('experiment_bundle', self.read_experiments)]}
            for key, future in futures.items():
                try:
                    if key == 'experiment_bundle':
                        experiments, profiles, warning = future.result()
                        value.update(experiments=experiments, profiles=profiles,
                                     experiment=next(iter(experiments.values()), {}))
                        if warning:
                            value['warnings'].append(warning)
                    else:
                        value[key] = future.result()
                    if key == 'gpus':
                        value['gpu_collected_ms'] = value['collected_ms']
                except Exception as exc:
                    value['warnings'].append(key+': '+str(exc))
                    if key == 'gpus':
                        value['gpu_stale'] = True
                    if key == 'processes':
                        value['processes_stale'] = True
                    if key == 'experiment_bundle':
                        value['experiment'] = {'state': 'read_error', 'error': str(exc)}
        with self.lock:
            if not value['gpu_stale']:
                self.history.append({'t': value['collected_ms'], 'gpus': [{k: g[k] for k in ['index', 'free_mib', 'used_mib', 'util_pct']}
                                     for g in value['gpus']], 'complete': value.get('experiment', {}).get('complete'),
                                     'completions': {e.get('profile_revision', key): e.get('complete')
                                         for key, e in value.get('experiments', {}).items()}})
            self.current = value

    def loop(self):
        while not self.stop.is_set():
            start = time.monotonic()
            try:
                self.collect()
            except Exception as exc:
                print('Collector error:', str(exc), flush=True)
            self.stop.wait(max(0.2, self.interval-(time.monotonic()-start)))

    def snapshot(self, since=0, experiment=None):
        with self.lock:
            result = dict(self.current)
            experiments = result.pop('experiments', {})
            selected = experiment or next(iter(experiments), None)
            if experiment and experiment not in experiments:
                raise ValueError('Unknown experiment')
            if selected:
                result['experiment'] = experiments[selected]
            revision = result.get('experiment', {}).get('profile_revision', selected)
            history = [dict(t=p['t'], gpus=p['gpus'],
                            complete=p.get('completions', {}).get(revision))
                       for p in self.history if p['t'] > since]
            return dict(result, history=history, interval_s=self.interval)



class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.settings_token = secrets.token_urlsafe(32)
        self.settings_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def authorized(self):
        expected = ('Bearer '+self.server.access_token).encode()
        supplied = self.headers.get('Authorization', '').encode()
        if not hmac.compare_digest(supplied, expected):
            self.send_json(403, {'error': 'Monitor authentication failed'})
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        parsed = urlsplit(self.path)
        code = 200
        content_type = 'application/json; charset=utf-8'
        if parsed.path == '/health':
            body = json.dumps(self.server.identity).encode()
        elif parsed.path == '/api/experiments':
            try:
                config = self.server.collector.config
                if not config:
                    raise ValueError('请使用实验配置模式启动监控')
                raw = json.loads(Path(config).read_text())
                validate_profiles(raw, self.server.collector.allowed_root)
                body = json.dumps(dict(experiments=raw['experiments'], token=self.server.settings_token), ensure_ascii=False).encode()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                code, body = 400, json.dumps({'error': str(exc)}).encode()
        elif parsed.path == '/api/snapshot':
            try:
                since = max(0, int(parse_qs(parsed.query).get('since', ['0'])[0]))
                experiment = parse_qs(parsed.query).get('experiment', [None])[0]
                body = json.dumps(self.server.collector.snapshot(since, experiment), ensure_ascii=False, allow_nan=False).encode()
            except (ValueError, TypeError):
                code, body = 400, b'{"error":"Invalid history cursor or experiment"}'
        elif parsed.path in ASSETS:
            name, content_type = ASSETS[parsed.path]
            body = (ROOT/name).read_bytes()
        else:
            code, body = 404, b'{"error":"Not found"}'
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not self.authorized():
            return
        port = self.server.server_port
        host = self.headers.get('Host', '')
        valid_host = host in ('127.0.0.1:'+str(port), 'localhost:'+str(port))
        if not valid_host or self.headers.get('Origin') != 'http://'+host or not secrets.compare_digest(self.headers.get('X-Monitor-Token', ''), self.server.settings_token):
            self.send_json(403, {'error':'请求来源无效，请刷新页面。'})
            return
        if self.path != '/api/experiments':
            self.send_json(404, {'error':'Not found'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= 65536 or self.headers.get('Transfer-Encoding'):
                raise ValueError('实验配置内容大小无效')
            item = json.loads(self.rfile.read(length))
            if not isinstance(item, dict):
                raise ValueError('实验配置需要是对象')
            name = item.get('name', '')
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                raise ValueError('请填写 1 至 120 字的实验名称')
            item = {k:v for k,v in item.items() if k in ('name','run_dir','adapter','unit','fields','state_map')}
            item.update(id='exp-'+uuid.uuid4().hex[:12], name=name.strip())
            config = self.server.collector.config
            if not config:
                raise ValueError('当前监控未配置实验列表')
            with self.server.settings_lock:
                raw = json.loads(Path(config).read_text())
                raw['experiments'].append(item)
                validate_profiles(raw, self.server.collector.allowed_root)
                atomic(config, raw)
            self.send_json(201, {'experiment':item, 'message':'实验已保存，下次采样时开始显示进度。'})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.send_json(400, {'error':str(exc)})

    def send_json(self, code, value):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)


def serve(a):
    server = MonitorServer(('127.0.0.1', a.port), Handler)
    server.access_token = a.access_token
    server.identity = {'service': SERVICE, 'fingerprint': fingerprint(), 'pid': os.getpid(),
                       'run_dir': str(Path(a.run_dir).resolve()) if a.run_dir else None,
                       'config': str(Path(a.config).resolve()) if a.config else None,
                       'allowed_root': str(Path(a.allowed_root).resolve()), 'interval': a.interval}
    server.collector = Collector(a.run_dir, a.interval, a.config, a.allowed_root)
    state = Path(a.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    atomic(state/'monitor.json', dict(server.identity, port=a.port))
    threading.Thread(target=server.collector.loop, daemon=True).start()
    print('Monitor listening on 127.0.0.1:'+str(a.port), flush=True)
    try:
        server.serve_forever()
    finally:
        server.collector.stop.set()
        server.server_close()


def health(a):
    try:
        request = Request('http://127.0.0.1:%d/health' % a.port,
                          headers={'Authorization': 'Bearer '+a.access_token})
        with DIRECT.open(request, timeout=2) as response:
            return json.load(response)
    except (OSError, ValueError):
        return {}


def ensure(a):
    state = Path(a.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    with (state/'launch.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = health(a)
        if existing:
            if existing.get('service') != SERVICE:
                raise RuntimeError('Monitor port is occupied by another service')
            expected_config = str(Path(a.config).resolve()) if a.config else None
            if existing.get('config') != expected_config or existing.get('allowed_root') != str(Path(a.allowed_root).resolve()) or existing.get('interval') != a.interval:
                raise RuntimeError('Existing monitor uses different settings; stop only the monitor before changing them')
            if not a.config and existing.get('run_dir') != (str(Path(a.run_dir).resolve()) if a.run_dir else None):
                raise RuntimeError('Existing monitor follows another experiment')
            if existing.get('fingerprint') == fingerprint():
                print(json.dumps(dict(existing, status='already_running'), indent=2))
                return
            record = read_json(state/'monitor.json')
            proc = Path('/proc')/str(record.get('pid', -1))
            command = (proc/'cmdline').read_bytes().split(b'\0')
            if record.get('pid') != existing.get('pid') or proc.stat().st_uid != os.getuid() or str(ROOT/'gpu_monitor.py').encode() not in command or b'serve' not in command:
                raise RuntimeError('Could not verify the old monitor process')
            os.kill(record['pid'], signal.SIGTERM)
            for _ in range(30):
                if not health(a):
                    break
                time.sleep(.2)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1')
        command = [sys.executable, '-B', str(ROOT/'gpu_monitor.py'), 'serve',
                   '--state-dir', a.state_dir, '--port', str(a.port), '--interval', str(a.interval),
                   '--allowed-root', a.allowed_root, '--token-file', a.token_file]
        if a.config:
            command.extend(['--config', a.config])
        elif a.run_dir:
            command.extend(['--run-dir', a.run_dir])
        with (state/'monitor.log').open('ab') as log:
            child = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(40):
            result = health(a)
            if result.get('service') == SERVICE and result.get('pid') == child.pid:
                print(json.dumps(dict(result, status='started'), indent=2))
                return
            if child.poll() is not None:
                break
            time.sleep(.25)
        raise RuntimeError('Monitor did not start; inspect '+str(state/'monitor.log'))


def main():
    p = argparse.ArgumentParser()
    p.add_argument('command', choices=['serve', 'ensure'])
    p.add_argument('--run-dir', help='Single Phase3-compatible experiment directory')
    p.add_argument('--config', help='Monitor-only experiment profiles JSON; reloaded each sample')
    p.add_argument('--allowed-root', default=str(Path.home()))
    p.add_argument('--state-dir', required=True)
    p.add_argument('--token-file', required=True)
    p.add_argument('--port', type=int, default=18765)
    p.add_argument('--interval', type=float, default=5)
    a = p.parse_args()
    if not 1 <= a.port <= 65535 or not 2 <= a.interval <= 60:
        p.error('Use a valid port and sampling interval 2..60 seconds')
    a.access_token = Path(a.token_file).read_text().strip()
    if not a.access_token or Path(a.token_file).stat().st_mode & 0o077:
        p.error('The monitor token file must be nonempty and accessible only to its owner')
    if a.config:
        load_profiles(a.config, a.allowed_root)
    elif a.run_dir:
        a.run_dir = str(within(a.run_dir, a.allowed_root))
    if a.command == 'serve':
        serve(a)
    else:
        ensure(a)


if __name__ == '__main__':
    main()
