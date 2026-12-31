"""Linux-only isolated classroom smoke test. No live URL or database accepted."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import pymysql
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import requests

ROOT = Path(__file__).resolve().parents[1]
N = 32
BASE = 'http://127.0.0.1:18963'
VERSION = '/accounts/student-app/version/'
LOGIN = '/accounts/login/'
MATERIAL = '/media/activity_files/2026/12/31/test.pdf'


def seed(tmp):
    import django
    django.setup()
    from django.core.management import call_command
    from django.db import connection
    from django.contrib.auth.hashers import make_password
    from accounts.models import CustomUser, Student
    from activities.models import Activity
    from django.utils import timezone
    assert connection.settings_dict['HOST'] == str(tmp / 'mysql.sock')
    call_command('migrate', run_syncdb=True, verbosity=0)
    teacher = CustomUser.objects.create(username='teacher', email='teacher@example.test', role='TEACHER')
    a = Activity.objects.create(teacher=teacher, section='Review', title='Discussion',
                                is_active=True, deadline=timezone.now()+timezone.timedelta(hours=1))
    room = a.chat_rooms.create(mode='group', label='Class')
    password = make_password('local-demo')
    for i in range(N):
        email = f's{i}@example.test'
        CustomUser.objects.create(username=email, email=email, role='STUDENT', password=password)
        member = Student.objects.create(teacher=teacher, email=email, name=f'S{i}', grade=1, class_no=1, number=i+1)
        room.members.add(member)
        a.target_students.add(member)
    room.messages.create(author=teacher, author_label='Teacher', body='Hello')
    pdf = tmp / MATERIAL.lstrip('/')
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b'%PDF-1.4' + bytes(4194296))
    connection.close()
    return room.pk, a.pk


def run(tmp):
    sys.path[:0] = [str(tmp), str(ROOT)]
    os.environ.update(DJANGO_SETTINGS_MODULE='class_settings', INGRID_ROOT=str(tmp),
                      INGRID_BIND='127.0.0.1', INGRID_PORT='18963', GOMAXPROCS='2',
                      PYTHONPATH=os.pathsep.join([str(tmp), str(ROOT)]))
    (tmp/'class_settings.py').write_text(
        "from config.test_settings import *\nMIGRATION_MODULES.update(auth=None, admin=None, contenttypes=None, sessions=None)\nfrom django.conf.global_settings import PASSWORD_HASHERS\n"
        "ALLOWED_HOSTS=['127.0.0.1']\nMEDIA_ROOT=__import__('os').environ['INGRID_ROOT']+'/media'\n"
        "DATABASES={'default':{'ENGINE':'django.db.backends.mysql','NAME':'classroom',"
        "'USER':'root','HOST':__import__('os').environ['INGRID_ROOT']+'/mysql.sock'}}\n")
    (tmp/'.runtime').mkdir(mode=0o700)
    (tmp/'releases').mkdir()
    shutil.copyfile(ROOT/'releases/ingrid-student.apk', tmp/'releases/ingrid-student.apk')
    room, activity = seed(tmp)
    from django.conf import settings
    ua = 'IngridStudentAndroid/' + settings.ANDROID_STUDENT_APP_VERSION
    clients = [requests.Session() for _ in range(N)]
    for client in clients:
        client.trust_env = False
        client.headers.update({'User-Agent': ua, 'X-Forwarded-Proto':'http'})
    processes = []
    try:
        with (tmp/'runtime.log').open('w') as log:
            for cmd in [
                [sys.executable,'-m','gunicorn','config.wsgi:application','--workers','2','--threads',
                 os.environ.get('INGRID_THREADS','4'),'--bind',f'unix:{tmp}/.runtime/gunicorn.sock'],
                [shutil.which('caddy'),'run','--config',str(ROOT/'config/Caddyfile')]]:
                processes.append(subprocess.Popen(cmd, cwd=tmp, stdout=log, stderr=log))
            for _ in range(100):
                if any(p.poll() is not None for p in processes):
                    raise RuntimeError('test service failed')
                try:
                    if clients[0].get(BASE+VERSION, timeout=2).status_code == 200:
                        break
                except requests.RequestException:
                    pass
                time.sleep(.2)
            else:
                raise RuntimeError('startup timeout')

            def wave(name, job, limit=15):
                gate = Barrier(N, timeout=20)
                def timed(i):
                    gate.wait()
                    start = time.monotonic()
                    job(clients[i], i)
                    return time.monotonic()-start
                with ThreadPoolExecutor(N) as pool:
                    times = sorted(pool.map(timed, range(N)))
                print(f'{name}: {N}/{N}, p95={times[-2]:.3f}s max={times[-1]:.3f}s', flush=True)
                assert max(times) < limit

            def version(c, i):
                res = c.get(BASE+VERSION, timeout=10)
                assert res.status_code == 200 and res.json()['version_code'] == settings.ANDROID_STUDENT_APP_VERSION_CODE

            def login_page(c, i):
                res = c.get(BASE+LOGIN, timeout=15)
                assert res.status_code == 200 and 'csrftoken' in c.cookies

            def login(c, i):
                res = c.post(BASE+LOGIN, data={'username':f's{i}@example.test','password':'local-demo',
                             'login_type':'student','csrfmiddlewaretoken':c.cookies['csrftoken']},
                             allow_redirects=False, timeout=20)
                assert res.status_code == 302 and 'sessionid' in c.cookies, res.status_code

            def unread(c, i):
                res = c.get(BASE+f'/activities/chat/room/{room}/unread/', timeout=10)
                assert res.status_code == 200 and res.json()['count'] == 1, res.status_code

            def slow_file(c, i):
                with c.get(BASE+MATERIAL, stream=True, timeout=20) as res:
                    assert res.status_code == 200 and res.headers['Accept-Ranges']=='bytes'
                    ready.wait()
                    length = 0
                    for chunk in res.iter_content(65536):
                        length += len(chunk)
                        time.sleep(.06)
                    assert length == 4194304

            probe = clients[0].get(BASE+VERSION, headers={'X-Forwarded-Proto':'https'}, timeout=5)
            assert probe.json()['download_url'].startswith('https://')
            def installer(c, i):
                res = c.get(BASE+'/accounts/student-app/download/', timeout=15)
                assert res.status_code == 200 and res.content == apk
            apk = (tmp/'releases/ingrid-student.apk').read_bytes()
            wave('APK', installer)
            wave('version', version, 5)
            wave('login form', login_page)
            wave('login POST', login)
            def dashboard(c, i):
                res = c.get(BASE+'/accounts/dashboard/', allow_redirects=False, timeout=15)
                assert res.status_code == 200, res.status_code

            def prepare(c, i):
                res = c.get(BASE+f'/activities/take/{activity}/', allow_redirects=False, timeout=15)
                assert res.status_code == 200 and 'prepChatButton' in res.text, res.status_code

            wave('dashboard', dashboard)
            wave('preparation', prepare)
            from activities.models import Question
            assert Question.objects.filter(activity_id=activity).count() == 1
            ready = Barrier(N+1, timeout=20)
            with ThreadPoolExecutor(N) as pool:
                downloads = [pool.submit(slow_file,c,i) for i,c in enumerate(clients)]
                ready.wait()
                wave('version during PDFs', version, 5)
                wave('unread during PDFs', unread)
                for download in downloads:
                    download.result()
                print('32/32 slow 4 MiB files complete')
            assert clients[0].get(BASE+MATERIAL, headers={'Range':'bytes=0-7'}, timeout=5).status_code == 206
    except Exception:
        print((tmp/'runtime.log').read_text()[-1400:])
        raise
    finally:
        for proc in reversed(processes):
            proc.terminate()
            proc.wait(timeout=30)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        mysql = [shutil.which('mysqld'), '--no-defaults', '--skip-networking', '--mysqlx=OFF',
                 f'--datadir={tmp}/db', f'--socket={tmp}/mysql.sock', f'--pid-file={tmp}/mysql.pid',
                 '--secure-file-priv=NULL', '--innodb-buffer-pool-size=64M']
        subprocess.run(mysql + ['--initialize-insecure'], check=True, cwd=tmp)
        server = subprocess.Popen(mysql, cwd=tmp)
        try:
            for _ in range(100):
                try:
                    with pymysql.connect(unix_socket=str(tmp/'mysql.sock'), user='root') as db:
                        db.cursor().execute('CREATE DATABASE classroom CHARACTER SET utf8mb4')
                    break
                except pymysql.OperationalError:
                    if server.poll() is not None:
                        raise
                    time.sleep(.1)
            else:
                raise RuntimeError('local MySQL failed to start')
            run(tmp)
        finally:
            server.terminate()
            server.wait(timeout=30)
