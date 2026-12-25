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
        # expire karo
        with config.LINKS_LOCK:
            config.LINKS[uid]['expires_at'] = (datetime.now() - timedelta(seconds=1)).isoformat()
        print('EXPIRED_CAM', c.get('/cam/' + uid).status_code)
        print('EXPIRED_STATUS', c.get('/status/' + uid).status_code)
        print('EXPIRED_UPLOAD', c.post('/upload', json={'unique_id': uid, 'photos': [d]}).status_code)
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
        print('EXPIRED_HTML', r404.status_code, '<h1>❌ Link Expired or Invalid</h1>' in h404 and h404.startswith('<!DOCTYPE html>'))
    """)
    assert "CAM 200" in r.stdout, r.stdout + r.stderr
    assert "BOT_DOWN 503 True" in r.stdout, r.stdout + r.stderr
    assert "BIG 200 30" in r.stdout, r.stdout
    assert "BAD_PHOTO 400" in r.stdout, r.stdout
    assert "EXPIRED_CAM 404" in r.stdout and "EXPIRED_STATUS 404" in r.stdout and "EXPIRED_UPLOAD 400" in r.stdout, r.stdout
    assert "LINKS_LEFT 0" in r.stdout, r.stdout
    assert "SCRIPT_IN_HTML False" in r.stdout, r.stdout
    assert "HTML_OK True" in r.stdout, r.stdout
    assert "EXPIRED_HTML 404 True" in r.stdout, r.stdout


def test_bot_py_standalone_needs_token():
    r = run_py("import runpy; runpy.run_path('bot.py', run_name='__main__')")
    assert r.returncode != 0 and "Missing environment variable(s): BOT_TOKEN" in (r.stderr + r.stdout), r.stdout + r.stderr
