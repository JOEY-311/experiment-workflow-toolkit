"""Mac-local dashboard bridge. Only its fixed SSH launcher can open Terminal."""
import argparse
import hmac
import json
from pathlib import Path
import secrets
import shlex
import subprocess
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler, Request

from gpu_monitor import ASSETS, ROOT, SERVICE, MonitorServer, fingerprint
from http.server import BaseHTTPRequestHandler

LOCAL_SERVICE = 'experiment_gpu_monitor_dashboard'
LAUNCHER = ROOT/'gpu_monitor_start.sh'
LAUNCH_COMMAND = 'bash '+shlex.quote(str(LAUNCHER))
DIRECT = build_opener(ProxyHandler({}))


def open_terminal():
    command = LAUNCH_COMMAND+' --from-web'
    # Only a fixed launcher path is interpolated; no browser-supplied command.
    quoted = '"'+command.replace('\\', '\\\\').replace('"', '\\"')+'"'
    result = subprocess.run(['osascript', '-e',
        'tell application "Terminal"\nactivate\ndo script '+quoted+'\nend tell'],
        capture_output=True, text=True, timeout=12)
    if result.returncode:
        raise RuntimeError('无法打开 Terminal；请允许此应用控制 Terminal，或使用页面显示的启动命令。')


class LocalServer(MonitorServer):
    def __init__(self, address, handler, args):
        super().__init__(address, handler)
        self.target = args.ssh_target
        self.collector_url = 'http://127.0.0.1:'+str(args.collector_port)
        self.access_token = Path(args.token_file).read_text().strip()
        self.fingerprint = fingerprint()
        self.token = secrets.token_urlsafe(32)
        self.action_lock = threading.Lock()
        self.last_launch = 0

    def upstream(self, path, timeout, data=None, headers=None):
        headers = dict(headers or {})
        headers['Authorization'] = 'Bearer '+self.access_token
        return DIRECT.open(Request(self.collector_url+path, data=data, headers=headers), timeout=timeout)

    def upstream_health(self):
        try:
            with self.upstream('/health', timeout=1) as response:
                result = json.load(response)
        except HTTPError:
            return False, '监控身份验证失败，请检查当前 SSH 连接或端口是否被占用。'
        except (OSError, ValueError):
            return False, None
        if result.get('service') != SERVICE or result.get('fingerprint') != self.fingerprint:
            return False, '已连接的监控服务或版本不同，请检查 SSH 终端。'
        return True, 'SSH 隧道已连接，正在读取服务器实时数据。'

    def connection(self):
        ready, error = self.upstream_health()
        waiting = bool(self.last_launch and time.monotonic()-self.last_launch < 120)
        return dict(ready=ready, state='connected' if ready else 'error' if error else 'waiting' if waiting else 'disconnected',
                    message=error or ('请在 Terminal 中完成 SSH 登录；连接就绪后本页自动更新。' if waiting else '尚未连接服务器。点击按钮，在 Terminal 中完成 SSH 登录。'),
                    target=self.target, command=LAUNCH_COMMAND, token=self.token)


class LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def valid_host(self):
        return self.headers.get('Host') == '127.0.0.1:'+str(self.server.server_port)

    def reply(self, code, body, content_type='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.valid_host():
            self.reply(403, {'error':'Invalid host'})
            return
        path = urlsplit(self.path).path
        if path == '/health':
            self.reply(200, {'service': LOCAL_SERVICE, 'target': self.server.target,
                             'collector_url': self.server.collector_url, 'root': str(ROOT)})
        elif path == '/api/connection':
            self.reply(200, self.server.connection())
        elif path in ('/api/snapshot', '/api/experiments'):
            ready, error = self.server.upstream_health()
            if not ready:
                self.reply(503, {'error':error or 'SSH 尚未连接，请点击“用 Terminal 连接 SSH”。'})
                return
            try:
                with self.server.upstream(self.path, timeout=3) as r:
                    self.reply(200, r.read())
            except HTTPError as exc:
                self.reply(exc.code, exc.read())
            except OSError:
                self.reply(503, {'error':'连接暂时中断，请检查 SSH 终端。'})
        elif path in ASSETS:
            name, mime = ASSETS[path]
            self.reply(200, (ROOT/name).read_bytes(), mime)
        else:
            self.reply(404, {'error':'Not found'})

    def do_POST(self):
        origin = 'http://127.0.0.1:'+str(self.server.server_port)
        if not self.valid_host() or self.headers.get('Origin') != origin :
            self.reply(403, {'error':'请求来源无效，请刷新本地页面。'})
            return
        if self.path == '/api/experiments':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 65536 or self.headers.get('Transfer-Encoding'):
                    raise ValueError('实验配置大小无效')
                body = self.rfile.read(length)
                ready, error = self.server.upstream_health()
                if not ready:
                    self.reply(503, {'error':error or '请先连接 SSH，再保存实验。'})
                    return
                headers = {'Origin':self.server.collector_url, 'Content-Type':'application/json',
                           'X-Monitor-Token':self.headers.get('X-Monitor-Token','')}
                with self.server.upstream('/api/experiments', timeout=4, data=body, headers=headers) as r:
                    self.reply(r.status, r.read())
            except HTTPError as exc:
                self.reply(exc.code, exc.read())
            except (OSError, ValueError) as exc:
                self.reply(400, {'error':str(exc)})
            return
        if not hmac.compare_digest(self.headers.get('X-Local-Token',''), self.server.token):
            self.reply(403, {'error':'请求来源无效，请刷新本地页面。'})
            return
        if self.path != '/api/connect':
            self.reply(404, {'error':'Not found'})
            return
        # Passwords and arbitrary commands are never accepted by this endpoint.
        if self.headers.get('Content-Length', '0') != '0' or self.headers.get('Transfer-Encoding'):
            self.reply(400, {'error':'此接口不接收密码或命令。'})
            return
        with self.server.action_lock:
            if self.server.last_launch and time.monotonic()-self.server.last_launch < 8:
                self.reply(429, {'error':'Terminal 已打开，请先完成登录。'})
                return
            if self.server.upstream_health()[0]:
                self.reply(200, self.server.connection())
                return
            try:
                open_terminal()
                self.server.last_launch = time.monotonic()
                self.reply(200, self.server.connection())
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                self.reply(500, {'error':str(exc)})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=18768)
    parser.add_argument('--collector-port', type=int, default=18765)
    parser.add_argument('--ssh-target', required=True)
    parser.add_argument('--token-file', required=True)
    args = parser.parse_args()
    with LocalServer(('127.0.0.1', args.port), LocalHandler, args) as server:
        print('GPU 本地监控：http://127.0.0.1:'+str(args.port), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__=='__main__':main()
