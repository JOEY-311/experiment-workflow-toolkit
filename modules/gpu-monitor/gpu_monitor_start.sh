#!/bin/bash
set -euo pipefail
umask 077

module_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f "$module_dir/.env" ]]; then
  printf '请先复制 .env.example 为 .env，并填写服务器和实验目录。\n' >&2
  exit 2
fi
source "$module_dir/.env"
: "${GPU_MONITOR_SSH_TARGET:?请填写 SSH 服务器}"
: "${GPU_MONITOR_ALLOWED_ROOT:?请填写服务器上的实验目录上级路径}"

target="$GPU_MONITOR_SSH_TARGET"
allowed_root="$GPU_MONITOR_ALLOWED_ROOT"
remote_dir="${GPU_MONITOR_REMOTE_DIR:-${allowed_root%/}/.experiment-gpu-monitor}"
remote_python="${GPU_MONITOR_REMOTE_PYTHON:-python3}"
local_python="${GPU_MONITOR_LOCAL_PYTHON:-python3}"
collector_port="${GPU_MONITOR_COLLECTOR_PORT:-18765}"
dashboard_port="${GPU_MONITOR_DASHBOARD_PORT:-18768}"
interval="${GPU_MONITOR_INTERVAL:-5}"
[[ "$target" != -* && "$allowed_root" == /* && "$remote_dir" == /* ]] || {
  printf '请填写有效的 SSH 服务器和远程绝对路径。\n' >&2
  exit 2
}
for port in "$collector_port" "$dashboard_port"; do
  [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] && ((port <= 65535)) || {
    printf '端口应为 1 至 65535。\n' >&2
    exit 2
  }
done
if [[ "$collector_port" == "$dashboard_port" ]]; then
  printf '采集端和网页需要使用不同的本机端口。\n' >&2
  exit 2
fi

mode="${1:-connect}"
case "$mode:$#" in
  connect:0|--from-web:1|--dashboard:1|--sync-config:2) ;;
  *) printf '用法：bash gpu_monitor_start.sh [--dashboard | --sync-config CONFIG.json]\n' >&2; exit 2 ;;
esac

remote_command() {
  "$local_python" -c 'import shlex, sys; print(" ".join(map(shlex.quote, sys.argv[1:])))' bash -c "$@"
}

if [[ "$mode" == '--sync-config' ]]; then
  sync_script=$(cat <<'REMOTE'
set -euo pipefail
umask 077
app=$1/app
[[ -f "$app/experiments.py" ]] || { printf '请先启动一次监控。\n' >&2; exit 1; }
tmp=$(mktemp "$app/config.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp"
cd -- "$app"
"$3" -B -c 'from experiments import load_profiles; import sys; load_profiles(*sys.argv[1:])' "$tmp" "$2"
mv -f -- "$tmp" experiments.json
printf '实验列表已同步，下次采样时更新。\n'
REMOTE
)
  ssh "$target" "$(remote_command "$sync_script" bash "$remote_dir" "$allowed_root" "$remote_python")" < "$2"
  exit 0
fi

state_dir="$module_dir/.state"
mkdir -p -- "$state_dir"
token_file="$state_dir/collector.token"
if [[ ! -s "$token_file" ]]; then
  tmp=$(mktemp "$state_dir/token.XXXXXX")
  trap 'rm -f -- "$tmp"' EXIT
  "$local_python" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$tmp"
  ln -- "$tmp" "$token_file" 2>/dev/null || [[ -s "$token_file" ]]
  rm -f -- "$tmp"
  trap - EXIT
fi

url="http://127.0.0.1:$dashboard_port"
dashboard_ready() {
  curl --noproxy '*' -fsS --max-time 1 "$url/health" 2>/dev/null |
    "$local_python" -c 'import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
root, target, port = sys.argv[1:]
sys.exit(data != {"service": "experiment_gpu_monitor_dashboard", "root": root,
                  "target": target, "collector_url": "http://127.0.0.1:"+port})' \
    "$module_dir" "$target" "$collector_port"
}

if [[ "$mode" != '--from-web' ]]; then
  if ! dashboard_ready; then
    nohup "$local_python" -B "$module_dir/local_app.py" --port "$dashboard_port" \
      --collector-port "$collector_port" --ssh-target "$target" --token-file "$token_file" \
      > "$state_dir/local_app.log" 2>&1 < /dev/null &
    for attempt in {1..25}; do
      if dashboard_ready; then break; fi
      sleep .2
    done
    if ! dashboard_ready; then
      printf '本地网页服务未能启动，请检查 %s\n' "$state_dir/local_app.log" >&2
      exit 1
    fi
  fi
  printf '本地监控页面 %s\n' "$url"
  if [[ "$(uname -s)" == 'Darwin' ]]; then open "$url"; fi
  if [[ "$mode" == '--dashboard' ]]; then exit 0; fi
fi

deploy_script=$(cat <<'REMOTE'
set -euo pipefail
umask 077
app=$1/app
state=$1/state
mkdir -p -- "$app" "$state"
stage=$(mktemp -d "$app/install.XXXXXX")
trap 'rm -rf -- "$stage"' EXIT
tar -xf - -C "$stage"
chmod 600 "$stage/collector.token"
if [[ -f "$state/collector.token" ]] && ! cmp -s "$state/collector.token" "$stage/collector.token"; then
  printf '此服务目录已绑定另一个本地配置，请使用原配置或更换监控目录及端口。\n' >&2
  exit 1
fi
if [[ ! -f "$state/collector.token" ]]; then
  ln -- "$stage/collector.token" "$state/collector.token" 2>/dev/null ||
    cmp -s "$stage/collector.token" "$state/collector.token"
fi
for asset in gpu_monitor.py experiments.py index.html app.js app.css; do mv -f -- "$stage/$asset" "$app/$asset"; done
if [[ ! -e "$app/experiments.json" ]]; then
  printf '{"experiments":[]}\n' > "$stage/experiments.json"
  ln -- "$stage/experiments.json" "$app/experiments.json" 2>/dev/null || [[ -f "$app/experiments.json" ]]
fi
"$3" -B "$app/gpu_monitor.py" ensure --config "$app/experiments.json" --allowed-root "$2" \
  --state-dir "$state" --token-file "$state/collector.token" --port "$4" --interval "$5"
printf 'SSH 监控已就绪。保持此终端连接，Ctrl+C 断开监控隧道。\n'
rm -rf -- "$stage"
trap - EXIT
exec sleep infinity
REMOTE
)
# Send only the collector code and authentication token, never experiment files.
COPYFILE_DISABLE=1 tar -cf - -C "$module_dir" gpu_monitor.py experiments.py index.html app.js app.css \
  -C "$state_dir" collector.token |
  ssh -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    -L "127.0.0.1:$collector_port:127.0.0.1:$collector_port" "$target" \
    "$(remote_command "$deploy_script" bash "$remote_dir" "$allowed_root" "$remote_python" "$collector_port" "$interval")"
