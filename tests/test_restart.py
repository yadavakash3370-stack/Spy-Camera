"""Bot restart / auto-recovery / clean shutdown tests."""
from test_failures import run_py


def test_conflict_then_auto_restart_recovers():
    r = run_py("""
        import os, time, mock_telegram, config
        os.environ['BOT_RESTART_COOLDOWN'] = '1'
        server, port = mock_telegram.start()
        config.TELEGRAM_API_BASE_URL = f'http://127.0.0.1:{port}/bot'
        config.TELEGRAM_FILE_BASE_URL = f'http://127.0.0.1:{port}/file/bot'
        import web_app
        client = web_app.app.test_client()

        def wait_for_state(want, timeout=10):
            end = time.time() + timeout
            while time.time() < end:
                st = web_app.get_bot_status()
                svc = web_app.get_bot()
                thread_dead = svc is None or not svc.is_alive()
                if st['state'] == want and thread_dead:
                    return st
                time.sleep(0.1)
            return web_app.get_bot_status()

        def request_until_state(want, timeout=10):
            # Render par har request (health check / page) ensure_bot_started() chalata hai
            end = time.time() + timeout
            while time.time() < end:
                client.get('/health')
                st = web_app.get_bot_status()
                svc = web_app.get_bot()
                if st['state'] == want and (svc is None or not svc.is_alive()):
                    return st
                time.sleep(0.3)
            return web_app.get_bot_status()

        client.get('/')
        print('START', web_app.get_bot_status()['state'])
        # 1) doosra instance chal pada -> Telegram Conflict
        with mock_telegram.LOCK:
            mock_telegram.STATE['fail_getupdates'] = (409, "Conflict: terminated by other getUpdates request")
        print('CONFLICT', wait_for_state('error')['state'])
        # 2) conflict abhi bhi hai -> restart hua par phir conflict -> error
        time.sleep(1.2)
        print('STILL_CONFLICT', request_until_state('error')['state'])
        # 3) doosra instance band ho gaya -> agli request par bot wapas chalu
        with mock_telegram.LOCK:
            mock_telegram.STATE['fail_getupdates'] = None
        time.sleep(1.2)
        st = request_until_state('running')
        print('RECOVERED', st['state'], st['running'], st['error'])
        # 4) aur ab /start ka reply bhi aata hai
        mock_telegram.push_text_update('/start', user_id=77)
        msgs = []
        for _ in range(50):
            msgs = [c for c in mock_telegram.STATE['calls'] if c['method'] == 'sendMessage']
            if msgs:
                break
            time.sleep(0.2)
        print('REPLIES', len(msgs), msgs[0]['fields']['text'][:30] if msgs else None)
        web_app.get_bot().stop()
        print('STOPPED', web_app.get_bot_status()['state'])
        server.shutdown()
    """, env_extra={"BOT_TOKEN": "123456:X"})
    out = r.stdout + r.stderr
    assert "START running" in r.stdout, out
    assert "CONFLICT error" in r.stdout, out
    assert "STILL_CONFLICT error" in r.stdout, out
    assert "RECOVERED running True None" in r.stdout, out
    assert "REPLIES 1 " in r.stdout, out
    assert "STOPPED stopped" in r.stdout, out


def test_restart_does_not_spawn_second_polling_while_running():
    r = run_py("""
        import os, time, mock_telegram, config
        server, port = mock_telegram.start()
        config.TELEGRAM_API_BASE_URL = f'http://127.0.0.1:{port}/bot'
        config.TELEGRAM_FILE_BASE_URL = f'http://127.0.0.1:{port}/file/bot'
        import web_app
        web_app.app.test_client().get('/')
        s1 = web_app.get_bot()
        time.sleep(0.3)
        for _ in range(5):
            web_app.app.test_client().get('/health')
            web_app.ensure_bot_started()
            web_app.start_bot()
            print('RESTART', web_app.restart_bot())
        print('SAME', web_app.get_bot() is s1)
        time.sleep(0.3)
        n_getme = len([c for c in mock_telegram.STATE['calls'] if c['method'] == 'getMe'])
        print('GETME_CALLS', n_getme)   # sirf 2: initialize + get_me (ek hi bot bana)
        web_app.get_bot().stop()
        server.shutdown()
    """, env_extra={"BOT_TOKEN": "123456:X"})
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "SAME True" in r.stdout, out
    assert r.stdout.count("RESTART False") == 5, out
    assert "GETME_CALLS 2" in r.stdout, out


def test_watchdog_brings_bot_back_and_start_replies():
    """Bot kisi wajah se band ho jaye (crash) to watchdog khud start karta hai aur /start phir reply karta hai."""
    r = run_py("""
        import os, time, mock_telegram, config
        os.environ['BOT_RESTART_COOLDOWN'] = '1'
        server, port = mock_telegram.start()
        config.TELEGRAM_API_BASE_URL = f'http://127.0.0.1:{port}/bot'
        config.TELEGRAM_FILE_BASE_URL = f'http://127.0.0.1:{port}/file/bot'
        import web_app
        client = web_app.app.test_client()
        client.get('/health')

        def wait(cond, timeout=12):
            end = time.time() + timeout
            while time.time() < end:
                if cond():
                    return True
                time.sleep(0.1)
            return False

        print('BEFORE', web_app.get_bot_status()['state'])
        # bot zabardasti band (jaise network/crash se band ho gaya)
        web_app.get_bot().stop()
        print('AFTER_STOP', web_app.get_bot_status()['state'])
        print('WATCHDOG_ALIVE', web_app.watchdog_status()['alive'])
        web_app._last_restart_attempt = 0
        print('TICK', web_app._watchdog_tick())
        ok = wait(lambda: web_app.get_bot_status()['state'] == 'running')
        print('RUNNING_AGAIN', ok, web_app.get_bot_status()['state'])

        mock_telegram.push_text_update('/start')
        got = wait(lambda: any('Welcome to Camera Capture Bot' in c['fields'].get('text', '')
                               for c in mock_telegram.STATE['calls'] if c['method'] == 'sendMessage'))
        print('START_REPLY', got)
        print('RESTARTS', web_app.watchdog_status()['restarts'] >= 1)
    """, env_extra={"BOT_WATCHDOG_INTERVAL": "20", "BOT_TOKEN": "123456:TEST-TOKEN"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "BEFORE running" in r.stdout, r.stdout + r.stderr
    assert "WATCHDOG_ALIVE True" in r.stdout, r.stdout
    assert "TICK True" in r.stdout, r.stdout
    assert "RUNNING_AGAIN True running" in r.stdout, r.stdout
    assert "START_REPLY True" in r.stdout, r.stdout
    assert "RESTARTS True" in r.stdout, r.stdout
