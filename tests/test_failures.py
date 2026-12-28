"""Failure / edge cases: galat token, missing token, Conflict, expired link, bada upload."""
import os
import subprocess
import sys
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable


def run_py(code, env_extra=None, timeout=40):
    env = {k: v for k, v in os.environ.items() if k not in ("BOT_TOKEN", "DISABLE_BOT", "WEBHOOK_URL", "RENDER_EXTERNAL_URL", "TELEGRAM_API_BASE_URL")}
    env["PYTHONPATH"] = ROOT + os.pathsep + os.path.join(ROOT, "tests")
    if env_extra:
        env.update(env_extra)
    env.setdefault("BOT_RESTART_COOLDOWN", "1")
    env.setdefault("BOT_WATCHDOG_INTERVAL", "0")   # tests deterministic rahen (watchdog alag test)
    env.setdefault("SEND_RETRY_INTERVAL", "0")     # send retry loop tests mein banda (alag test hai)
    return subprocess.run([PY, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=timeout, env=env, cwd=ROOT)


def test_placeholder_token_is_treated_as_missing():
    r = run_py("""
        import config, web_app
        print('MISSING', config.missing_config())
        print('STATUS', web_app.get_bot_status())
    """, env_extra={"BOT_TOKEN": "YOUR_BOT_TOKEN_HERE", "DISABLE_BOT": "1"})
    assert "MISSING ['BOT_TOKEN']" in r.stdout, r.stdout + r.stderr


def test_empty_env_values_do_not_crash():
    """Kabhi-kabhi dashboard mein env var khaali chhoot jaata hai (PORT="", BOT_TOKEN=" ") - app phir bhi uthe."""
    r = run_py("""
        import config
        print('PORT', config.PORT)
        print('MISSING', config.missing_config())
        import web_app
        h = web_app.app.test_client().get('/health')
        print('STATUS', h.status_code, h.get_json()['token_configured'])
        print('BASE', config.web_base_url())
    """, env_extra={"PORT": "", "BOT_TOKEN": "  ", "WEBHOOK_URL": ""})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PORT 5000" in r.stdout, r.stdout + r.stderr
    assert "MISSING ['BOT_TOKEN']" in r.stdout, r.stdout
    assert "STATUS 200 False" in r.stdout, r.stdout
    assert "BASE http://localhost:5000" in r.stdout, r.stdout


def test_missing_token_does_not_crash_web_service():
    r = run_py("""
        import web_app
        h = web_app.app.test_client().get('/health')
        print('STATUS', h.status_code, h.get_json())
        home = web_app.app.test_client().get('/')
        print('HOME', home.status_code)
    """)
    assert r.returncode == 0, r.stderr
    assert "STATUS 200" in r.stdout and "'token_configured': False" in r.stdout, r.stdout + r.stderr
    assert "'state': 'error'" in r.stdout and "BOT_TOKEN" in r.stdout
    assert "HOME 200" in r.stdout


def test_invalid_token_is_reported_not_crashed():
    import mock_telegram
    server, port = mock_telegram.start()

    # InvalidToken tab aata hai jab Telegram "Unauthorized" / "Not Found" bole
    class BadHandler(mock_telegram.Handler):
        def do_POST(self):
            if self.path.rstrip('/').endswith(('getMe', 'deleteWebhook')):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                return self._reply({"ok": False, "error_code": 401, "description": "Unauthorized"})
            return super().do_POST()

    from http.server import ThreadingHTTPServer
    import threading
    srv = ThreadingHTTPServer(("127.0.0.1", 0), BadHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    bad_port = srv.server_address[1]

    r = run_py("""
        import web_app, time
        print('STATUS', web_app.get_bot_status())
    """, env_extra={"BOT_TOKEN": "999999:BAD", "TELEGRAM_API_BASE_URL": f"http://127.0.0.1:{bad_port}/bot"})
    assert r.returncode == 0, r.stderr
    assert "Invalid token" in r.stdout or "BOT_TOKEN galat" in r.stdout, r.stdout + r.stderr
    assert "'state': 'error'" in r.stdout, r.stdout


def test_conflict_is_reported_clearly():
    """Conflict mock ko worker process ke ANDAR chalana padta hai (STATE shared hona chahiye)."""
    r = run_py("""
        import os, time, mock_telegram, config
        server, port = mock_telegram.start()
        import config
        config.TELEGRAM_API_BASE_URL = f'http://127.0.0.1:{port}/bot'
        config.TELEGRAM_FILE_BASE_URL = f'http://127.0.0.1:{port}/file/bot'
        import web_app
        web_app.app.test_client().get('/')   # bot start ho jaaye
        time.sleep(0.5)
        print('BEFORE', web_app.get_bot_status()['state'], 'base_url=', config.TELEGRAM_API_BASE_URL)
        # ab getUpdates Conflict de (jaise doosra instance chal raha ho)
        with mock_telegram.LOCK:
            mock_telegram.STATE['fail_getupdates'] = (409, "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running")
        for _ in range(50):
            if web_app.get_bot_status()['state'] == 'error':
                break
            time.sleep(0.2)
        print('STATUS', web_app.get_bot_status())
        server.shutdown()
    """, env_extra={"BOT_TOKEN": "123456:X"})
    assert "BEFORE running" in r.stdout, r.stdout + r.stderr
    assert r.returncode == 0, r.stderr
    assert "Conflict" in r.stdout, r.stdout + r.stderr
    assert "'state': 'error'" in r.stdout, r.stdout


def test_webhook_url_fallbacks():
    r = run_py("""
        import os, importlib, config
        os.environ['PORT'] = '10000'
        importlib.reload(config)
        print('LOCAL', config.web_base_url())
        os.environ['RENDER_EXTERNAL_URL'] = 'https://spy-cam-abc.onrender.com/'
        importlib.reload(config)
        print('RENDER', config.web_base_url())
        os.environ['WEBHOOK_URL'] = 'https://my-own-domain.com/'
        importlib.reload(config)
        print('CUSTOM', config.web_base_url())
    """)
    assert "LOCAL http://localhost:10000" in r.stdout, r.stdout + r.stderr
    assert "RENDER https://spy-cam-abc.onrender.com" in r.stdout, r.stdout
    assert "CUSTOM https://my-own-domain.com" in r.stdout, r.stdout


def test_expiry_and_limits():
    r = run_py("""
        import os, base64
        os.environ['DISABLE_BOT'] = '1'
        import config, bot, web_app
        from datetime import datetime, timedelta
        link, uid = bot.create_link_record(1, 'x', None)
        c = web_app.app.test_client()
        print('CAM', c.get('/cam/' + uid).status_code)
        jpg = base64.b64encode(b'jpegdata').decode()
        d = 'data:image/jpeg;base64,' + jpg
        # bot band hai -> upload par saaf error aana chahiye (503), "sent successfully" nahi
        r = c.post('/upload', json={'unique_id': uid, 'photos': [d]})
        print('BOT_DOWN', r.status_code, 'connected nahi' in r.get_json()['error'])
        # bot chal raha hai (fake) -> bada upload 30 tak cut hota hai
        svc = bot.BotService('x')
        svc.state = 'running'
        svc.running = True
        web_app._bot_service = svc
        r = c.post('/upload', json={'unique_id': uid, 'photos': [d] * 50})
        print('BIG', r.status_code, r.get_json()['count'])
        # invalid photo data
        r = c.post('/upload', json={'unique_id': uid, 'photos': ['not-a-data-url']})
        print('BAD_PHOTO', r.status_code)
        # expire karo (jaagne ka grace bhi 0 karke)
        config.WAKE_GRACE_SECONDS = 0
        with config.LINKS_LOCK:
            config.LINKS[uid]['expires_at'] = (datetime.now() - timedelta(seconds=1)).isoformat()
        ex = c.get('/cam/' + uid)
        print('EXPIRED_CAM', ex.status_code, 'Link Expired' in ex.get_data(as_text=True))
        print('EXPIRED_STATUS', c.get('/status/' + uid).status_code, c.get('/status/' + uid).get_json()['status'])
        print('EXPIRED_UPLOAD', c.post('/upload', json={'unique_id': uid, 'photos': [d]}).status_code)
        print('INVALID_CAM', c.get('/cam/0fa53855').status_code, 'Link Invalid or Expired' in c.get('/cam/0fa53855').get_data(as_text=True))
        print('GARBAGE_CAM', c.get('/cam/<script>').status_code)
        print('INVALID_UPLOAD', c.post('/upload', json={'unique_id': '0fa53855', 'photos': [d]}).status_code)
        print('LINKS_LEFT', len(config.LINKS))
        # script injection: home page par bot ka error message escape hona chahiye
        svc = bot.BotService('x')
        svc.state = 'error'
        svc.last_error = '<script>alert(1)</script>'
        web_app._bot_service = svc
        html = c.get('/').get_data(as_text=True)
        print('SCRIPT_IN_HTML', '<script>alert(1)</script>' in html)
        print('HTML_OK', html.startswith('<!DOCTYPE html>'), '<h2>' in html, '&lt;script&gt;alert(1)&lt;/script&gt;' in html, '&lt;div' not in html, repr(html[:300]))
        r404 = c.get('/cam/nope')
        h404 = r404.get_data(as_text=True)
        print('EXPIRED_HTML', r404.status_code, '<h1>⚠️ Link Invalid or Expired</h1>' in h404 and h404.startswith('<!DOCTYPE html>'))
    """)
    assert "CAM 200" in r.stdout, r.stdout + r.stderr
    assert "BOT_DOWN 503 True" in r.stdout, r.stdout + r.stderr
    assert "BIG 200 30" in r.stdout, r.stdout
    assert "BAD_PHOTO 400" in r.stdout, r.stdout
    # link hai par time khatam -> 410 'expired' (invalid se alag); unknown id -> 404 'invalid'
    assert "EXPIRED_CAM 410 True" in r.stdout, r.stdout
    assert "EXPIRED_STATUS 410 expired" in r.stdout, r.stdout
    assert "EXPIRED_UPLOAD 410" in r.stdout, r.stdout
    assert "INVALID_CAM 404 True" in r.stdout, r.stdout
    assert "GARBAGE_CAM 404" in r.stdout, r.stdout
    assert "INVALID_UPLOAD 404" in r.stdout, r.stdout
    assert "LINKS_LEFT 1" in r.stdout, r.stdout
    assert "SCRIPT_IN_HTML False" in r.stdout, r.stdout
    assert "HTML_OK True" in r.stdout, r.stdout
    assert "EXPIRED_HTML 404 True" in r.stdout, r.stdout


def test_pending_photos_are_retried_until_delivered():
    """Photos server tak pahunchi, Telegram pe nahi gayi -> retry loop hi dobara bhejta hai."""
    r = run_py("""
        import os, time
        os.environ['DISABLE_BOT'] = '1'
        import bot, web_app, config
        link, uid = bot.create_link_record(9, 'x', None)
        with config.LINKS_LOCK:
            config.LINKS[uid]['photos'] = [b'jpeg'] * 2
            config.LINKS[uid]['status'] = 'photos_received'
        print('PENDING', len(web_app._pending_sends()))

        web_app._bot_service = None          # bot chal nahi raha -> retry nahi
        print('TICK_NO_BOT', web_app._pending_send_tick())

        calls = []
        web_app.send_photos_in_background = lambda u: calls.append(u)

        class FakeService:
            running = True

        web_app._bot_service = FakeService()
        print('TICK', web_app._pending_send_tick())
        time.sleep(0.4)
        print('CALLED', calls == [uid])
        print('STATUS', config.LINKS[uid]['status'], config.LINKS[uid]['send_attempts'])
        print('TICK2', web_app._pending_send_tick())     # 'sending' hai - 60s tak dobara nahi
        print('CALLS_STILL_ONE', calls == [uid])
    """)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PENDING 1" in r.stdout, r.stdout + r.stderr
    assert "TICK_NO_BOT 0" in r.stdout, r.stdout
    assert "TICK 1" in r.stdout, r.stdout
    assert "CALLED True" in r.stdout, r.stdout
    assert "STATUS sending 1" in r.stdout, r.stdout
    # 'sending' state 60s tak dobara nahi chhedte (loop na bane)
    assert "TICK2 0" in r.stdout, r.stdout
    assert "CALLS_STILL_ONE True" in r.stdout, r.stdout


def test_send_failure_is_recorded_not_silently_completed():
    """Bot band ho to 'completed' mat likho - status send_failed + wajah (/status mein)."""
    r = run_py("""
        import os
        os.environ['DISABLE_BOT'] = '1'
        import bot, web_app
        link, uid = bot.create_link_record(123, 'x', None)
        with __import__('config').LINKS_LOCK:
            __import__('config').LINKS[uid]['photos'] = [b'jpeg'] * 3
        web_app._bot_service = None          # bot chal nahi raha
        web_app.send_photos_in_background(uid)
        st = web_app.app.test_client().get('/status/' + uid).get_json()
        print('STATUS', st['status'])
        print('ERROR_RECORDED', bool(st['last_send_error']))
    """)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "STATUS send_failed" in r.stdout, r.stdout + r.stderr
    assert "ERROR_RECORDED True" in r.stdout, r.stdout + r.stderr


def test_webhook_url_with_webhook_path_is_cleaned():
    """Galti se WEBHOOK_URL=https://app.onrender.com/webhook (ya poora camera link) diya ho to bhi link sahi bane."""
    r = run_py("""
        import os, importlib, config
        cases = [
            'https://spy-camera-ckfb.onrender.com/webhook',
            'https://spy-camera-ckfb.onrender.com/webhook/',
            'https://spy-camera-ckfb.onrender.com/webhook/cam/0fa53855',
            'https://spy-camera-ckfb.onrender.com/cam/0fa53855',
            'https://spy-camera-ckfb.onrender.com/cam',
            '  https://spy-camera-ckfb.onrender.com/webhook//  ',
            'spy-camera-ckfb.onrender.com/webhook',
            'https://my-own-domain.com/app',      # asli path jo humara nahi hai: chhedna nahi chahiye
            'https://my-own-domain.com/app/0fa53855',
        ]
        for c in cases:
            os.environ['WEBHOOK_URL'] = c
            importlib.reload(config)
            print('BASE', repr(c), '->', config.web_base_url())
        os.environ['WEBHOOK_URL'] = 'https://spy-camera-ckfb.onrender.com/webhook'
        importlib.reload(config)
        import bot
        link, uid = bot.create_link_record(1, 'x', None)
        print('LINK', link)
    """)
    out = r.stdout + r.stderr
    assert "BASE 'https://spy-camera-ckfb.onrender.com/webhook' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE 'https://spy-camera-ckfb.onrender.com/webhook/' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE 'https://spy-camera-ckfb.onrender.com/webhook/cam/0fa53855' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE 'https://spy-camera-ckfb.onrender.com/cam/0fa53855' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE 'https://spy-camera-ckfb.onrender.com/cam' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE '  https://spy-camera-ckfb.onrender.com/webhook//  ' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE 'spy-camera-ckfb.onrender.com/webhook' -> https://spy-camera-ckfb.onrender.com" in out, out
    assert "BASE 'https://my-own-domain.com/app' -> https://my-own-domain.com/app" in out, out
    assert "app/0fa53855' -> https://my-own-domain.com/app\n" not in out, out   # asli path kata nahi
    assert "LINK https://spy-camera-ckfb.onrender.com/cam/" in out, out
    assert "extra path" in out, out   # warning log mein


def test_old_webhook_prefixed_links_work_and_404_page_is_helpful():
    r = run_py("""
        import base64
        import os
        os.environ['DISABLE_BOT'] = '1'
        import config, bot, web_app
        link, uid = bot.create_link_record(1, 'x', None)
        with config.LINKS_LOCK:
            config.LINKS[uid]['photo'] = 'https://api.telegram.org/file/bot123/photos/x.jpg'
            config.LINKS[uid]['photo_bytes'] = b'cached-jpeg'   # download na karna pade
        svc = bot.BotService('x')                                # bot "chal raha hai" (fake) - upload accept ho
        svc.state = 'running'
        svc.running = True
        web_app._bot_service = svc
        c = web_app.app.test_client()
        old = c.get('/webhook/cam/' + uid)
        body = old.get_data(as_text=True)
        print('OLD_CAM', old.status_code, '"/webhook"' in body,
              ('/webhook/photo/' + uid) in body, 'id="video"' in body)
        new = c.get('/cam/' + uid).get_data(as_text=True)
        print('NEW_CAM', "'/upload'" in new, ('/photo/' + uid) in new)
        r_photo = c.get('/webhook/photo/' + uid)
        print('OLD_PHOTO_ROUTE', r_photo.status_code, r_photo.data)
        d = 'data:image/jpeg;base64,' + base64.b64encode(b'jpeg').decode()
        print('OLD_UPLOAD', c.post('/webhook/upload', json={'unique_id': uid, 'photos': [d]}).status_code)
        print('OLD_STATUS', c.get('/webhook/status/' + uid).status_code)
        missing = c.get('/webhook/cam/0fa53855')     # galat prefix wala purana link, id maujood nahi
        html = missing.get_data(as_text=True)
        print('MISSING', missing.status_code, 'Link Invalid or Expired' in html and 'The requested URL was not found' not in html)
        unknown = c.get('/koi-aur-page')            # sach mein maujood nahi -> hamara 404 help page
        uhtml = unknown.get_data(as_text=True)
        print('UNKNOWN', unknown.status_code, 'Page nahi mila' in uhtml and 'The requested URL was not found' not in uhtml)
        print('HOME_OK', c.get('/').status_code, c.get('/health').status_code)
    """)
    out = r.stdout + r.stderr
    assert "OLD_CAM 200 True True True" in out, out
    assert "NEW_CAM True True" in out, out
    assert "OLD_PHOTO_ROUTE 200 b'cached-jpeg'" in out, out
    assert "OLD_UPLOAD 200" in out, out
    assert "OLD_STATUS 200" in out, out
    assert "MISSING 404 True" in out, out
    assert "UNKNOWN 404 True" in out, out
    assert "HOME_OK 200 200" in out, out


def test_bot_py_standalone_needs_token():
    r = run_py("import runpy; runpy.run_path('bot.py', run_name='__main__')")
    assert r.returncode != 0 and "Missing environment variable(s): BOT_TOKEN" in (r.stderr + r.stdout), r.stdout + r.stderr
