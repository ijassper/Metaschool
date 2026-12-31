#!/bin/bash
# Restart only this checkout's Gunicorn. Run git pull --ff-only separately.
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$project_dir"
if [[ -x "$project_dir/.venv/bin/python" ]]; then
    python_bin="$project_dir/.venv/bin/python"
else
    python_bin="$(command -v python)"
fi
command -v flock >/dev/null || { echo 'flock가 없어 중복 재시작을 방지할 수 없습니다.'; exit 1; }
exec 9> .restart.lock
flock -n 9 || { echo '이미 재시작 중입니다.'; exit 1; }
export PROCTOR_FFMPEG="${PROCTOR_FFMPEG:-/web/tools/ffmpeg/ffmpeg-linux-amd64}"
"$python_bin" -m gunicorn --version
if [[ ! -x "$PROCTOR_FFMPEG" ]]; then
    echo "FFmpeg 실행파일을 확인하세요: $PROCTOR_FFMPEG"
    exit 1
fi
"$PROCTOR_FFMPEG" -hide_banner -encoders 2>/dev/null | grep -E ' libx264 ' >/dev/null || {
    echo 'FFmpeg libx264 인코더 확인에 실패했습니다.'; exit 1;
}
# Never advertise a mandatory update while the previous installer is still served.
if [[ -f releases/ingrid-student.sha256 ]]; then
    sha256sum --check releases/ingrid-student.sha256
fi
echo '1. 설치된 코드의 환경 및 DB 검사'
"$python_bin" -m pip install -r requirements.txt
"$python_bin" manage.py check
"$python_bin" manage.py migrate --noinput

app_masters() {
    "$python_bin" - "$project_dir" <<'PY'
import os
import sys
root = os.path.realpath(sys.argv[1])
targets = {}
for name in os.listdir('/proc'):
    if not name.isdigit():
        continue
    try:
        path = '/proc/' + name
        if os.stat(path).st_uid != os.getuid():
            continue
        with open(path + '/cmdline', 'rb') as handle:
            command = handle.read().replace(b'\0', b' ').decode(errors='replace')
        if 'gunicorn' not in command or 'config.wsgi:application' not in command:
            continue
        if os.path.realpath(path + '/cwd') != root:
            continue
        with open(path + '/stat') as handle:
            parent = int(handle.read().rsplit(')', 1)[1].split()[1])
        targets[int(name)] = parent
    except (OSError, ValueError):
        continue
for pid, parent in targets.items():
    if parent not in targets:
        print(pid)
PY
}

export INGRID_ROOT="$project_dir"
edge="$project_dir/.runtime/caddy"
bind="0.0.0.0:8080"
if [[ -x "$edge" ]]; then
    export GOMAXPROCS=2
    "$edge" validate --config config/Caddyfile
    chmod 700 .runtime
    [[ -s releases/ingrid-student.apk ]] || { echo '학생 APK가 없습니다.'; exit 1; }
    bind="unix:$project_dir/.runtime/gunicorn.sock"
fi

# Keep the process count stable on shared hosting. Bound concurrent database users.
threads="${INGRID_THREADS:-$("$python_bin" scripts/worker_capacity.py)}"
echo "Gunicorn: 2 workers x $threads threads"
[[ "$threads" =~ ^[1-8]$ ]] || { echo 'INGRID_THREADS must be 1..8'; exit 1; }
if [[ -f .runtime/caddy.pid ]]; then
    edge_pid="$(cat .runtime/caddy.pid)"
    if [[ "$edge_pid" =~ ^[0-9]+$ && "$(readlink "/proc/$edge_pid/exe" || true)" == "$edge" ]]; then
        kill -TERM "$edge_pid"
        for attempt in {1..25}; do
            kill -0 "$edge_pid" 2>/dev/null || break
            sleep 1
        done
    fi
fi
echo '2. 이 프로젝트의 기존 Gunicorn 정상 종료'
masters="$(app_masters)"
for pid in $masters; do
    kill -TERM "$pid"
done
for attempt in {1..30}; do
    remaining="$(app_masters)"
    [[ -z "$remaining" ]] && break
    sleep 1
done
if [[ -n "$(app_masters)" ]]; then
    echo '기존 서버가 아직 종료 중입니다. 요청 완료 후 다시 실행하세요. 강제 종료하지 않습니다.'
    exit 1
fi
if ! "$python_bin" - <<'PY'
import socket
import sys

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('0.0.0.0', 8080))
    except OSError as error:
        print('8080 포트를 사용할 수 없습니다: {}'.format(error), file=sys.stderr)
        sys.exit(1)
PY
then
    echo '8080 포트가 다른 프로세스에 의해 사용 중입니다. 새 서버를 실행하지 않습니다.'
    exit 1
fi

echo '3. FFmpeg 설정을 포함하여 서버 시작'
nohup "$python_bin" -m gunicorn config.wsgi:application \
    --bind "$bind" --workers 2 --worker-class gthread --threads "$threads" --timeout 200 \
    --pid "$project_dir/gunicorn.pid" --access-logfile - --error-logfile - \
    --access-logformat '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" duration_ms=%(M)s request_id=%({x-request-id}o)s' \
    >> "$project_dir/gunicorn-runtime.log" 2>&1 9>&- < /dev/null &
new_pid=$!
if [[ -x "$edge" ]]; then
    for attempt in {1..20}; do
        [[ -S .runtime/gunicorn.sock ]] && break
        sleep 1
    done
    nohup "$edge" run --config config/Caddyfile --pidfile .runtime/caddy.pid \
        >> "$project_dir/caddy-runtime.log" 2>&1 9>&- < /dev/null &
    edge_pid=$!
fi
ready=false
for attempt in {1..20}; do
    if ! kill -0 "$new_pid" 2>/dev/null; then break; fi
    if [[ -x "$edge" ]] && ! kill -0 "$edge_pid" 2>/dev/null; then
        tail -n 12 caddy-runtime.log
        break
    fi
    if "$python_bin" - <<'PY'
import sys
import urllib.request
import urllib.error
request = urllib.request.Request('http://127.0.0.1:8080/accounts/student-app/version/', headers={'Host': 'schoolingrid.com'})
try:
    with urllib.request.urlopen(request, timeout=2) as response:
        status = response.status
except urllib.error.HTTPError as error:
    status = error.code
except (OSError, urllib.error.URLError):
    sys.exit(1)
sys.exit(0 if status == 200 else 1)
PY
    then ready=true; break; fi
    sleep 1
done
if [[ "$ready" != true ]]; then
    echo '서버 시작 확인 실패. 아래 로그를 확인하세요.'
    tail -n 50 "$project_dir/gunicorn-runtime.log"
    exit 1
fi
echo "서버 시작 확인 완료 (PID: $new_pid). 브라우저에서 사이트를 확인하세요."
echo '로그: tail -f /web/metaschool/gunicorn-runtime.log'
