"""
Startup regression tests.

Asli bug (Render par): kuch python-telegram-bot / Python versions par `Application` object ke
paas `__dict__` nahi hota, isliye bot.py ki purani line

    application._bot_service = self

`AttributeError: 'Application' object has no attribute '_bot_service' and no __dict__ for
setting new attributes` deti thi. Bot kabhi start hi nahi hota tha -> /start par koi reply nahi,
/health par state "error".

Yeh test usi behaviour ko zabardasti banata hai (Application ka __setattr__ guard karke) aur
check karta hai ki bot phir bhi start ho kar /start ka reply de.
"""
from test_failures import run_py


def test_bot_starts_when_application_forbids_new_attributes():
    r = run_py("""
        import os, time, mock_telegram, config
        os.environ['BOT_RESTART_COOLDOWN'] = '1'
        server, port = mock_telegram.start()
        config.TELEGRAM_API_BASE_URL = f'http://127.0.0.1:{port}/bot'
        config.TELEGRAM_FILE_BASE_URL = f'http://127.0.0.1:{port}/file/bot'

        # Render jaisa mahaul: Application par naya attribute set karna fail hota hai
        from telegram.ext import Application
        _original_setattr = Application.__setattr__

        def strict_setattr(self, name, value):
            if name == '_bot_service':
                raise AttributeError(
                    "'Application' object has no attribute '_bot_service' and no __dict__ "
                    "for setting new attributes"
                )
            return _original_setattr(self, name, value)

        Application.__setattr__ = strict_setattr

        import web_app
        client = web_app.app.test_client()
        client.get('/health')

        def state():
            return web_app.get_bot_status()['state']

        end = time.time() + 12
        while time.time() < end and state() != 'running':
            time.sleep(0.1)
        print('STATE', state())
        print('ERROR', web_app.get_bot_status().get('error'))

        mock_telegram.push_text_update('/start')
        got = False
        for _ in range(60):
            if any('Welcome to Camera Capture Bot' in c['fields'].get('text', '')
                   for c in mock_telegram.STATE['calls'] if c['method'] == 'sendMessage'):
                got = True
                break
            time.sleep(0.2)
        print('START_REPLY', got)
    """, env_extra={"BOT_TOKEN": "123456:TEST-TOKEN", "BOT_WATCHDOG_INTERVAL": "0"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "STATE running" in r.stdout, r.stdout + r.stderr
    assert "START_REPLY True" in r.stdout, r.stdout + r.stderr


def test_watchdog_thread_heals_itself_and_health_reports_it():
    r = run_py("""
        import os, time, mock_telegram, config
        os.environ['BOT_RESTART_COOLDOWN'] = '1'
        server, port = mock_telegram.start()
        config.TELEGRAM_API_BASE_URL = f'http://127.0.0.1:{port}/bot'
        config.TELEGRAM_FILE_BASE_URL = f'http://127.0.0.1:{port}/file/bot'
        import web_app
        client = web_app.app.test_client()
        client.get('/health')
        print('ALIVE_FIRST', web_app.watchdog_status()['alive'])
        # thread mar gaya (kisi bhi wajah se) - /health usko dobara chalu karta hai
        web_app._watchdog_thread = None
        print('ALIVE_AFTER', web_app.watchdog_status()['alive'])
        print('HEALTH', 'watchdog' in client.get('/health').get_json())
    """, env_extra={"BOT_TOKEN": "123456:TEST-TOKEN", "BOT_WATCHDOG_INTERVAL": "20"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ALIVE_FIRST True" in r.stdout, r.stdout + r.stderr
    assert "ALIVE_AFTER True" in r.stdout, r.stdout + r.stderr
    assert "HEALTH True" in r.stdout, r.stdout + r.stderr
